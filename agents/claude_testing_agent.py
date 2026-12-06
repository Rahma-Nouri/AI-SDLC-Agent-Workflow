"""Claude Testing Agent (W2, issue #96): independent tests for a waiting backend branch.

Why: in the 5 Dec experiment, Claude Code (headless), given only the task, its
acceptance criteria and the source, wrote tests that found real parser bugs
which the Gemini code agent's own tests never checked (layout, superscripts,
text encodings). An independent tester does not share the code agent's blind spots.

What it does: ONE `claude -p` call writes one pytest file. The workflow saves it
as a record (outputs/independent_tests/), runs it once in the pilot's .venv and
saves a report. The human sees the result at H3 and decides; nothing here
approves, fixes or revises anything.

Trust: the model-written tests run in the pilot venv without a human reading
them first, the same trust the workflow already gives the code agent's tests.
"""

import ast
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import PurePosixPath
from typing import Literal

from agents.agent_contracts import ContractModel, LlmUsage

MODEL = "sonnet"
TIMEOUT_SECONDS = 900
DISALLOWED_TOOLS = "Bash,PowerShell,Edit,Write,NotebookEdit,WebFetch,WebSearch"
# Fixed arguments only. The prompt goes on stdin: on Windows an npm-installed
# `claude` is a .cmd file, so cmd.exe would read an argument, and characters such
# as & | > ^ % in task text could start another command.
CLAUDE_ARGS = [
    "-p", "--model", MODEL, "--output-format", "json", "--max-turns", "2",
    "--disallowedTools", DISALLOWED_TOOLS,
]
RECORDS_FOLDER = "outputs/independent_tests"

RULES = """\
You are an independent testing agent. You did NOT write the code below and you must not trust it.
Write ONE pytest test file that checks whether the code REALLY meets each acceptance criterion. Rules:
- Create every test file or document (for example a PDF) at runtime, in pytest's tmp_path or in memory; no files from disk, no network.
- Never write files into the current working directory.
- Think about realistic inputs that could break the code, not only easy ones.
- Each test starts with a one-line comment naming the criterion it checks.
- A test must FAIL if the code does not really meet the criterion. Do not write tests that can only pass.
- Output ONLY the content of the Python file: no explanation, no markdown code fences."""


class ClaudeTestingError(RuntimeError):
    """The Claude call could not produce tests (missing command, not logged in, error answer)."""


class FailingTest(ContractModel):
    name: str
    error: str


class IndependentTestReport(ContractModel):
    """outputs/independent_tests/<task>_<timestamp>_report.json"""

    task_id: str
    branch: str
    test_file: str
    status: Literal["passed", "failed", "error", "invalid_output"]
    passed: int = 0
    failed: int = 0
    errors: int = 0
    failing_tests: list[FailingTest] = []
    detail: str = ""  # invalid_output / error: why
    model: str | None = None
    duration_seconds: float | None = None  # the Claude call
    usage: LlmUsage | None = None
    # total_cost_usd of `claude -p` is a list-price equivalent; on a Pro plan it is not billed.
    cost_usd_list_equivalent: float | None = None
    source_files: list[str] = []
    test_command: str | None = None
    output_tail: str = ""


class GeneratedTests(ContractModel):
    text: str
    model: str | None
    duration_seconds: float
    usage: LlmUsage
    cost_usd_list_equivalent: float | None

    def summary_line(self):
        tokens = (
            f"{self.usage.prompt_tokens:,} -> {self.usage.output_tokens:,} tokens"
            if self.usage.prompt_tokens is not None and self.usage.output_tokens is not None
            else "tokens not reported"
        )
        cost = (
            f"list-price equivalent ${self.cost_usd_list_equivalent:.2f}, not billed on Pro"
            if self.cost_usd_list_equivalent is not None else "no cost reported"
        )
        return (f"Claude Testing Agent answered in {self.duration_seconds:.1f} s "
                f"({self.model or 'model not reported'}, {tokens}, {cost})")


def module_name(path):
    """pilot/app/backend/parser.py -> pilot.app.backend.parser"""
    return ".".join(PurePosixPath(path).with_suffix("").parts)


def build_prompt(task, sources, requirements):
    """The whole prompt (sent on stdin): rules, task, criteria, allowed packages, source files."""
    criteria = "\n".join(f"{number}. {text}" for number, text in enumerate(task.get("acceptance_criteria", []), 1))
    packages = requirements.strip() or "(no requirements.txt)"
    parts = [
        RULES,
        f"\nTask {task['task_id']} \"{task.get('title', '')}\": {task.get('description', '')}",
        f"Acceptance criteria:\n{criteria or '(none given)'}",
        "Packages: use only these packages and the standard library (pytest is available):\n" + packages,
        "The code under test (the files the code agent changed, without its own tests):",
    ]
    for path, text in sources.items():
        hint = f" (import it as: import {module_name(path)})" if path.endswith(".py") else ""
        parts.append(f"\n===== {path}{hint}\n{text}")
    return "\n".join(parts) + "\n"


def default_runner(args, input_text, cwd, env, timeout):
    """subprocess.run with UTF-8 both ways (5 Dec: a PowerShell pipe turned UTF-8 into mojibake)."""
    return subprocess.run(
        args, input=input_text, capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=cwd, env=env, timeout=timeout, shell=False, check=False,
    )


def parse_usage(data, duration_seconds, error=None):
    """LlmUsage from the JSON answer; a missing key stays None (never guess)."""
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}

    def number(key):
        value = usage.get(key)
        return value if isinstance(value, int) else None

    inputs = [number("input_tokens"), number("cache_creation_input_tokens"), number("cache_read_input_tokens")]
    prompt = sum(inputs) if all(value is not None for value in inputs) else None
    output = number("output_tokens")
    return LlmUsage(
        requests=1, prompt_tokens=prompt, output_tokens=output,
        total_tokens=prompt + output if prompt is not None and output is not None else None,
        attempts=1, duration_seconds=round(duration_seconds, 1), waited_seconds=0, error=error,
    )


def answer_model(data):
    """The model name is the key of modelUsage ("claude-sonnet-5-5")."""
    models = data.get("modelUsage")
    return next(iter(models)) if isinstance(models, dict) and models else None


class ClaudeTestingAgent:
    def __init__(self, runner=None, executable=None, timeout=TIMEOUT_SECONDS):
        self.runner = runner or default_runner
        self.executable = executable
        self.timeout = timeout

    def generate(self, prompt):
        executable = self.executable or shutil.which("claude")
        if not executable:
            raise ClaudeTestingError(
                "The 'claude' command was not found. Install Claude Code, run 'claude' once to log in, then try again."
            )
        # CLAUDECODE is set inside a Claude Code session; a nested `claude` may refuse to start with it.
        env = {key: value for key, value in os.environ.items() if key != "CLAUDECODE"}
        start = time.monotonic()
        # An empty temporary folder: Claude has nothing to read there, and no tool may write.
        with tempfile.TemporaryDirectory(prefix="claude-tests-") as cwd:
            try:
                completed = self.runner([executable, *CLAUDE_ARGS], prompt, cwd, env, self.timeout)
            except FileNotFoundError as error:
                raise ClaudeTestingError(f"The 'claude' command could not be started: {error}") from error
            except subprocess.TimeoutExpired as error:
                raise ClaudeTestingError(f"Claude gave no answer within {self.timeout} s.") from error
        duration = time.monotonic() - start

        stdout, stderr = completed.stdout or "", completed.stderr or ""
        if completed.returncode != 0:
            raise ClaudeTestingError(
                f"claude exited with code {completed.returncode}: {(stderr or stdout).strip()[-800:]} "
                "(if it says you are not logged in, run 'claude' once and log in)"
            )
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError as error:
            raise ClaudeTestingError(f"claude did not answer with JSON: {stdout.strip()[:300]}") from error
        if not isinstance(data, dict):
            raise ClaudeTestingError("claude answered with JSON that is not an object.")
        if data.get("is_error") or not isinstance(data.get("result"), str):
            raise ClaudeTestingError(
                f"claude reported an error (subtype {data.get('subtype')}, api_error_status "
                f"{data.get('api_error_status')}): {str(data.get('result'))[:500]}"
            )
        cost = data.get("total_cost_usd")
        return GeneratedTests(
            text=data["result"], model=answer_model(data), duration_seconds=round(duration, 1),
            usage=parse_usage(data, duration),
            cost_usd_list_equivalent=cost if isinstance(cost, (int, float)) else None,
        )


FENCE = re.compile(r"```[a-zA-Z0-9_-]*\n(.*?)```", re.DOTALL)


def clean_code(text):
    """The Python file without markdown fences or text around them."""
    match = FENCE.search(text)
    return (match.group(1) if match else text).strip() + "\n"


def python_problem(code):
    """None if the code parses, else the syntax error."""
    try:
        ast.parse(code)
    except SyntaxError as error:
        return f"not valid Python (line {error.lineno}): {error.msg}"
    return None


SUMMARY_COUNT = re.compile(r"(\d+) (passed|failed|errors?)\b")
FAILURE_LINE = re.compile(r"^(FAILED|ERROR) (\S+?)(?: - (.*?))?\r?$", re.MULTILINE)
# "____ test_name ____" then the first "E   ..." line: the error, also when pytest left
# it out of the short summary (it does that when the line would be wider than the terminal).
SECTION_ERROR = re.compile(r"^_{3,} (?:ERROR collecting )?(\S+) _{3,}\r?$.*?^E\s+(.*?)\r?$", re.MULTILINE | re.DOTALL)


def first_errors(output):
    """{test name or file: first E line} from the failure sections of a pytest output."""
    return {name.split("::")[-1]: message.strip() for name, message in SECTION_ERROR.findall(output)}


def read_pytest_result(output, exit_code):
    """(status, passed, failed, errors, failing tests) from a pytest -q output."""
    counts = {"passed": 0, "failed": 0, "error": 0}
    summary = [line for line in output.splitlines() if " in " in line and SUMMARY_COUNT.search(line)]
    if summary:
        for number, kind in SUMMARY_COUNT.findall(summary[-1]):
            counts["error" if kind.startswith("error") else kind] = int(number)
    sections = first_errors(output)
    failing = []
    for kind, target, message in FAILURE_LINE.findall(output):
        name = target.split("::", 1)[-1]
        error = message or sections.get(name) or sections.get(PurePosixPath(target).name) or kind.lower()
        failing.append(FailingTest(name=name, error=error.strip()[:300]))
    if counts["error"] or (not counts["passed"] and not counts["failed"]) or exit_code not in (0, 1):
        status = "error"
    elif counts["failed"]:
        status = "failed"
    else:
        status = "passed"
    return status, counts["passed"], counts["failed"], counts["error"], failing
