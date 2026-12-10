"""I21 (metric M7): `python main.py --usage-report`, the LLM usage per task and provider.

Why: the evaluation needs what each task cost in calls, tokens, time and failures,
but the usage is spread over four record folders of the pilot workspace and the
same call is often stored twice. This module only READS outputs/: no LLM call,
no approval, no file written.

Where the usage is (see the I21 design):
- proposed_changes/<task>_<role>_[label]<ts>_report.json   llm_usage (one agent call)
- test_results/<task>_<kind>_<ts>.json                      llm_usage (sum of a loop or H3 revise,
                                                            failed calls included)
- approvals/<task>_H2b|H2_<decision>_<ts>.json              llm_usage (the Architect's call)
- independent_tests/<task>_<ts>_report.json                 usage (the Claude Testing Agent)
"""

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from agents.agent_contracts import LlmUsage
from agents.correction_loop import AGENT_REPORT

GEMINI = "Gemini"
CLAUDE = "Claude Testing Agent"
FOLDERS = ("proposed_changes", "test_results", "approvals", "independent_tests")
TIMESTAMP = re.compile(r"(\d{8}_\d{6}_\d{6})")
APPROVAL_TASK = re.compile(r"^(?P<task>.+?)_H(?:2b|2|3)_")
TOTAL_FIELDS = ("attempts", "prompt_tokens", "output_tokens", "total_tokens", "seconds")

KNOWN_GAPS = (
    "A MAX_TOKENS stop has no error mark: it looks like an answer without a proposal (listed above).",
    "A refused first patch (for example a syntax check) and a failed docs revise save no usage.",
    "The Orchestrator's Gemini calls are not recorded.",
    "Records from before I1 (all of T1, early T2) have no usage.",
)


@dataclass
class UsageRow:
    folder: str
    file: str  # <folder>/<name>, for the footer
    task: str
    provider: str
    usage: LlmUsage
    timestamp: str = ""
    role: str | None = None  # proposals only: backend, frontend, docs
    label: str | None = None  # proposals only: None = first patch, "revise1_", "fix1_"...
    cost_usd: float | None = None  # Claude only: list-price equivalent


@dataclass
class Collected:
    rows: list = field(default_factory=list)
    without_usage: Counter = field(default_factory=Counter)  # folder -> number of records
    warnings: list = field(default_factory=list)


@dataclass
class Deduplicated:
    kept: list = field(default_factory=list)
    skipped: list = field(default_factory=list)  # (proposal file, test result that holds it)
    unmatched: list = field(default_factory=list)  # proposal files counted although they should be held
    no_proposal: list = field(default_factory=list)  # answered calls that left no proposal


@dataclass
class Totals:
    calls: int = 0
    attempts: int = 0
    prompt_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    seconds: float = 0.0
    errors: Counter = field(default_factory=Counter)
    cost_usd: float = 0.0
    has_cost: bool = False
    unreported: set = field(default_factory=set)  # fields that some call did not report

    def add(self, row):
        usage = row.usage
        if usage.requests == 0:
            return  # a loop that needed no fix: no request was sent
        self.calls += 1
        values = (usage.attempts, usage.prompt_tokens, usage.output_tokens, usage.total_tokens,
                  usage.duration_seconds)
        for name, value in zip(TOTAL_FIELDS, values):
            # Never guess a missing count (a failed call, a record from before I16):
            # add what was reported and mark the sum as a lower bound.
            if value is None:
                self.unreported.add(name)
            else:
                setattr(self, name, getattr(self, name) + value)
        # sum_llm_usage joins several failures as "503, 429".
        self.errors.update(code.strip() for code in (usage.error or "").split(",") if code.strip())
        if row.provider == CLAUDE:
            if row.cost_usd is None:
                self.unreported.add("cost")
            else:
                self.cost_usd += row.cost_usd
                self.has_cost = True


def _timestamp(name):
    match = TIMESTAMP.search(name)
    return match.group(1) if match else ""


def collect_usages(pilot_root):
    """Every usage object in the pilot's record folders, as UsageRow (duplicates included)."""

    outputs = Path(pilot_root) / "outputs"
    collected = Collected()
    for folder in FOLDERS:
        # Patch files in proposed_changes are JSON too, but only the reports carry usage.
        pattern = "*_report.json" if folder == "proposed_changes" else "*.json"
        for path in sorted((outputs / folder).glob(pattern)):
            name = f"{folder}/{path.name}"
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
                collected.warnings.append(f"{name}: not readable as JSON ({error})")
                continue
            if not isinstance(data, dict):
                collected.warnings.append(f"{name}: not a JSON object")
                continue
            raw = data.get("usage" if folder == "independent_tests" else "llm_usage")
            if raw is None:
                # Approvals are not "missing" usage: H3 records never hold any, and an
                # H2b versions-only revise stores None because it sent no request.
                if folder != "approvals":
                    collected.without_usage[folder] += 1
                continue
            try:
                usage = LlmUsage.model_validate(raw)
            except ValidationError as error:
                collected.warnings.append(f"{name}: usage does not match LlmUsage ({error.error_count()} errors)")
                continue

            row = UsageRow(folder=folder, file=name, task=str(data.get("task_id") or "?"),
                           provider=CLAUDE if folder == "independent_tests" else GEMINI,
                           usage=usage, timestamp=_timestamp(path.name))
            if folder == "approvals":
                match = APPROVAL_TASK.match(path.name)
                row.task = match.group("task") if match else "?"  # UI-stack, architecture
            elif folder == "proposed_changes":
                match = AGENT_REPORT.search(path.name)
                if match:
                    row.role, row.label = match.group("role"), match.group("label")
            elif folder == "independent_tests":
                row.cost_usd = data.get("cost_usd_list_equivalent")
            collected.rows.append(row)
    return collected


def _is_held_by_test_result(row):
    """A backend/frontend fix or revise proposal: its call is also summed in a test result.

    The first patch has no test result that counts it ("the first patch has its own
    report"), and a docs revise writes no test result at all: both count themselves.
    """
    return row.folder == "proposed_changes" and row.label is not None and row.role in ("backend", "frontend")


def deduplicate(rows):
    """Remove the proposals whose call is already in a loop or H3 revise test result.

    Rule by record type, not by equal numbers: a proposal belongs to the next test
    result of its task (written after the proposal), which may also sum several fix
    calls. The proposal must fit into what that result still holds (requests and
    output tokens); if not, it is counted and listed as unmatched instead of hidden.
    """

    result = Deduplicated()
    tests = sorted((row for row in rows if row.folder == "test_results"), key=lambda row: row.timestamp)
    remaining = {row.file: [row.usage.requests, row.usage.output_tokens] for row in tests}
    holds_proposal = set()
    skipped_files = set()

    for proposal in sorted((row for row in rows if _is_held_by_test_result(row)), key=lambda row: row.timestamp):
        holder = next((test for test in tests
                       if test.task == proposal.task and test.timestamp >= proposal.timestamp), None)
        budget = remaining.get(holder.file) if holder else None
        output = proposal.usage.output_tokens
        fits = (budget is not None and proposal.usage.requests <= budget[0]
                and (output is None or budget[1] is None or output <= budget[1]))
        if not fits:
            result.unmatched.append(proposal.file)
            continue
        budget[0] -= proposal.usage.requests
        if output is not None and budget[1] is not None:
            budget[1] -= output
        result.skipped.append((proposal.file, holder.file))
        skipped_files.add(proposal.file)
        holds_proposal.add(holder.file)

    result.kept = [row for row in rows if row.file not in skipped_files]
    # An answered call (no error) whose test result holds no proposal: the agent's
    # answer was refused or cut off, e.g. the T6 MAX_TOKENS stop. Only a hint.
    result.no_proposal = [test.file for test in tests
                          if test.usage.requests > 0 and not test.usage.error and test.file not in holds_proposal]
    return result


def summarise(rows, key=lambda row: (row.task, row.provider)):
    """Totals per key (default: per task and provider)."""

    totals = {}
    for row in rows:
        totals.setdefault(key(row), Totals()).add(row)
    return {group: total for group, total in totals.items() if total.calls}


def _task_order(group):
    task, provider = group
    match = re.fullmatch(r"T(\d+)", task)
    return (0, int(match.group(1)), "", provider) if match else (1, 0, task, provider)


def _number(totals, name, decimals=0):
    value = getattr(totals, name)
    text = f"{value:,.{decimals}f}"
    return text + "*" if name in totals.unreported else text


def _errors(totals):
    return ", ".join(f"{code} x{count}" for code, count in sorted(totals.errors.items())) or "-"


def format_table(rows, collected, deduplicated):
    """One table (per task and provider, then totals) and the footer, as text."""

    header = ("Task", "Provider", "Calls", "Attempts", "Prompt tok", "Output tok", "Total tok", "Seconds", "Errors")
    per_task = summarise(rows)
    per_provider = summarise(rows, key=lambda row: ("TOTAL", row.provider))
    everything = summarise(rows, key=lambda row: ("TOTAL", "all providers"))

    def line(group, totals):
        return (group[0], group[1], str(totals.calls), _number(totals, "attempts"),
                _number(totals, "prompt_tokens"), _number(totals, "output_tokens"),
                _number(totals, "total_tokens"), _number(totals, "seconds", 1), _errors(totals))

    body = [line(group, per_task[group]) for group in sorted(per_task, key=_task_order)]
    totals = [line(group, per_provider[group]) for group in sorted(per_provider)]
    totals += [line(group, total) for group, total in everything.items()]
    widths = [max(len(cells[i]) for cells in [header, *body, *totals]) for i in range(len(header))]

    def render(cells):
        # Text left, numbers right, so the columns can be compared at a glance.
        return "  ".join(cell.ljust(width) if i in (0, 1, 8) else cell.rjust(width)
                         for i, (cell, width) in enumerate(zip(cells, widths)))

    rule = "  ".join("-" * width for width in widths)
    out = ["LLM usage per task and provider (I21, read-only: no LLM call, no file written)", "",
           render(header), rule, *map(render, body), rule, *map(render, totals), ""]

    claude = per_provider.get(("TOTAL", CLAUDE))
    if claude and claude.has_cost:
        # The Claude Testing Agent runs on the student's Pro plan: the CLI reports a
        # list price, but nothing is billed per call.
        out.append(f"Claude Testing Agent: list-price equivalent ${claude.cost_usd:.2f}, not billed (Pro plan).")
        out.append("")

    out.append("Notes")
    out.append("- calls = records with at least one request (a loop that sums several fix calls counts once);"
               " attempts = requests sent, retries included.")
    out.append("- * = some calls did not report this value (failed calls, records from before I16):"
               " the sum of the reported values is shown.")
    out.append(f"- Duplicates skipped ({len(deduplicated.skipped)}): proposals whose call is also in a test result:")
    out += [f"    {proposal} -> {holder}" for proposal, holder in deduplicated.skipped]
    out.append(f"- Unmatched proposals ({len(deduplicated.unmatched)}): counted, but no test result holds them:")
    out += [f"    {name}" for name in deduplicated.unmatched]
    out.append(f"- Answered calls without a proposal ({len(deduplicated.no_proposal)}):"
               " possible MAX_TOKENS stop or refused answer:")
    out += [f"    {name}" for name in deduplicated.no_proposal]
    without = ", ".join(f"{folder} {count}" for folder, count in sorted(collected.without_usage.items()))
    out.append(f"- Records without usage (not counted): {without or 'none'}")
    if collected.warnings:
        out.append(f"- Warnings ({len(collected.warnings)}): files skipped:")
        out += [f"    {warning}" for warning in collected.warnings]
    out.append("- Known gaps, so every total is a LOWER bound:")
    out += [f"    {gap}" for gap in KNOWN_GAPS]
    return "\n".join(out)


def usage_report(pilot_root):
    """The whole report as text (main.py prints it)."""

    collected = collect_usages(pilot_root)
    deduplicated = deduplicate(collected.rows)
    return format_table(deduplicated.kept, collected, deduplicated)
