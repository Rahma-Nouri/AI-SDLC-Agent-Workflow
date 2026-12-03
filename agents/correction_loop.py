"""Correction loop: Testing Agent -> Backend Agent (one fix) -> Testing Agent.

After the Pilot Git Agent has committed a patch on its agent branch, this loop:

1. runs the tests the Backend Agent declared (its "tests_added"),
2. if they fail, gives the failure report to the Backend Agent for ONE fix,
3. lets the Pilot Git Agent commit the fix on the same branch,
4. runs the tests again.

The tests are frozen during a fix: the fix may change code, not tests.
The loop never approves anything. Its report ends with "ready_for_review" or
"needs_revision", and the human decides at H3.
"""

import json
import re
from pathlib import Path, PurePosixPath
from typing import Literal, NamedTuple, Optional, Pattern

from agents.agent_contracts import ContractModel, LlmUsage, sum_llm_usage
from agents.output_validation import (
    ValidationFinding, check_removed_assertions, check_report_claims, known_test_names, validate_files,
)
from agents.pilot_environment import EnvironmentResult
from agents.pilot_git_agent import FrozenFilesError, PilotGitError, branch_role, branch_task_id
from agents.testing_workflow import run_task_tests

MAX_FIX_ATTEMPTS = 1
FROZEN_PREFIXES = ("tests/",)


class FrozenTests(NamedTuple):
    """Which files are tests: they are run, and they stay frozen during a fix."""

    folder: str  # where the tests live, for example "tests/"
    description: str  # how the agent's instructions name them
    name_pattern: Optional[Pattern] = None  # None: every file in the folder is a test

    def is_test(self, path):
        return path.startswith(self.folder) and (
            self.name_pattern is None or bool(self.name_pattern.search(PurePosixPath(path).name))
        )

    def on_branch(self, git_agent):
        """The test files the agent branch added or changed."""
        return [path for path in git_agent.files_added_on_branch(self.folder) if self.is_test(path)]


BACKEND_TESTS = FrozenTests("tests/", "any file under tests/")


def frontend_tests(frontend_folder):
    """Frontend tests sit next to the code, so they are found by name: App.test.tsx, api.spec.ts."""
    folder = frontend_folder.rstrip("/")
    return FrozenTests(
        f"{folder}/",
        f"any test file (*.test.* or *.spec.*) under {folder}/",
        re.compile(r"\.(test|spec)\.[^.]+$"),
    )

# Only the end of a long pytest output is kept: it holds the failures and summary.
OUTPUT_TAIL_CHARS = 4000


class TestRunSummary(ContractModel):
    __test__ = False  # not a pytest test class

    attempt: int  # 0 = the first run, 1 = after the first fix
    command: str
    exit_code: int | None
    passed: bool
    output_tail: str


class FixAttempt(ContractModel):
    attempt: int
    outcome: Literal["committed", "rejected_frozen_tests", "failed"]
    detail: str
    patch_path: str | None = None
    code_commit: str | None = None


class CorrectionLoopReport(ContractModel):
    task_id: str
    branch: str
    tests_generated: list[str]  # declared by the Backend Agent
    tests_run: list[str]  # the declared tests that really exist and were run
    environment: list[EnvironmentResult] = []  # one check before each test run
    # Automatic checks on the branch's code (P1.8). Warnings only: shown at H3.
    validation: list[ValidationFinding] = []
    runs: list[TestRunSummary]
    fix_attempts: list[FixAttempt]
    final_result: Literal["passed", "failed", "no_tests", "environment_not_ready"]
    decision: Literal["ready_for_review", "needs_revision"]
    # What started this report: the automatic loop, a re-test, or an H3 "revise".
    trigger: Literal["automatic", "retest", "h3_revise"] = "automatic"
    human_feedback: str | None = None
    tests_may_change: bool = False  # only ever True by a human decision at H3
    # All Gemini requests of this loop or revision, added up (the first patch has its own report).
    llm_usage: LlmUsage | None = None
    # I17: all other test files of the checkout, run once after the task tests (evidence only).
    regression_tests: list[str] = []
    regression_owners: dict[str, str] = {}  # test file -> owning task ("?" = unknown)
    regression_runs: list[TestRunSummary] = []
    regression_not_run: list[str] = []  # warnings: which tests could not run, and why
    regression_result: Literal["passed", "failed", "not_run", "none"] | None = None  # None: not checked


def agent_usage(agent, result=None):
    """The usage of the agent's latest Gemini request.

    result: the agent's result, when it returned one. Without it (the agent
    raised an error), the agent may still have received an answer and spent
    tokens, so we read what the agent saved before its checks failed.
    """
    usage = getattr(result, "llm_usage", None) if result is not None else getattr(agent, "last_llm_usage", None)
    # Test fakes have no real usage: anything that is not an LlmUsage counts as "no request".
    return usage if isinstance(usage, LlmUsage) else None


# <task>_<role>_<timestamp>_report.json is the first patch of an attempt (role =
# backend, frontend or docs); a label such as fix1_ or revise1_ before the timestamp
# marks a later change.
AGENT_REPORT = re.compile(
    r"_(?P<role>backend|frontend|docs)_(?P<label>[a-z]+\d+_)?(?P<timestamp>\d{8}_\d{6}_\d{6})_report\.json$"
)

# Problems a warning-only check may meet; it then stays silent instead of stopping the run.
CHECK_ERRORS = (PilotGitError, AttributeError, OSError, ValueError)


def agent_reports_on_branch(git_agent, pilot_root, task_id, role="backend"):
    """The reports of this role's agent for this task and attempt, oldest first."""
    found = []
    for path in git_agent.files_added_on_branch("outputs/proposed_changes/"):
        name = PurePosixPath(path).name
        match = AGENT_REPORT.search(name)
        if match and name.startswith(f"{task_id}_{role}_") and (Path(pilot_root) / path).is_file():
            found.append((match["timestamp"], match["label"], name, path))
    found.sort(key=lambda item: item[0])

    # A branch also keeps the records of earlier failed attempts as evidence.
    # This attempt starts at its newest first patch, so skip what came before it.
    first_patches = [index for index, item in enumerate(found) if item[1] is None]
    if first_patches:
        found = found[first_patches[-1]:]

    reports = []
    for _timestamp, _label, name, path in found:
        data = json.loads((Path(pilot_root) / path).read_text(encoding="utf-8"))
        if data.get("task_id") == task_id:
            reports.append({**data, "file_name": name})
    return reports


def report_claim_findings(git_agent, pilot_root):
    """I6 R1-R3 on the newest agent report of the waiting branch (its current claims)."""
    try:
        branch = git_agent.current_agent_branch()
        role = branch_role(branch)
        reports = agent_reports_on_branch(git_agent, pilot_root, branch_task_id(branch), role)
        if not reports:
            return []
        newest = reports[-1]
        report_file = f"outputs/proposed_changes/{newest['file_name']}"
        return check_report_claims(report_file, newest, role, known_test_names(pilot_root))
    except CHECK_ERRORS:
        return []


def removed_assertion_findings(git_agent, commits, frozen=None):
    """I6 R4 on the test files that each fix or revision commit changed."""
    is_test = frozen.is_test if frozen else BACKEND_TESTS.is_test
    findings = []
    try:
        for commit in commits:
            for path in git_agent.files_changed_in_commit(commit):
                if not is_test(path):
                    continue
                old = git_agent.read_file_at(f"{commit}~1", path)
                new = git_agent.read_file_at(commit, path) or ""
                if old is not None:
                    findings += check_removed_assertions(path, old, new, commit)
    except CHECK_ERRORS:
        return findings
    return findings


def validate_branch(git_agent, pilot_root, fix_commits=(), frozen=None):
    """Run the automatic checks: code files the branch changed (A, B), the agent's
    newest report (R1-R3), and test files changed by fix or revision commits (R4)."""
    try:
        changed = [path for path in git_agent.files_added_on_branch(".") if not path.startswith("outputs/")]
    except Exception:
        return []
    return (
        validate_files(pilot_root, changed)
        + report_claim_findings(git_agent, pilot_root)
        + removed_assertion_findings(git_agent, fix_commits, frozen)
    )


def committed_fixes(fixes):
    """The code commits of the fixes or revisions that were committed."""
    return [fix.code_commit for fix in fixes if fix.code_commit]


def regression_fields(suites, ownership, orchestrator, task, pilot_root, architecture, tests_run, tested):
    """I17: the regression report fields; only when the branch's code was really tested."""
    if suites is None or not tested:
        return {}
    return suites.run_regression(orchestrator, task, pilot_root, architecture, tests_run, ownership)


def summarize_run(evidence, attempt):
    check = evidence["testing_result"]["checks"][0]
    return TestRunSummary(
        attempt=attempt,
        command=check["command"],
        exit_code=check["exit_code"],
        passed=check["passed"],
        output_tail=(check["output"] or "")[-OUTPUT_TAIL_CHARS:],
    )


def fix_instructions(base_instructions, branch, failed_run, frozen_tests, frozen=BACKEND_TESTS):
    """Add the real failure evidence to the normal Orchestrator instructions."""
    return (
        f"{base_instructions}\n\n"
        "CORRECTION REQUEST\n"
        f"Your earlier patch is committed on branch {branch}, and its tests FAILED.\n"
        f"Command: {failed_run.command}\n"
        f"Exit code: {failed_run.exit_code}\n"
        "End of the test output:\n"
        f"{failed_run.output_tail}\n\n"
        "Fix the code so that these tests pass. The existing files in the project "
        "context are the current state of the branch.\n"
        f"The tests are FROZEN: do not change {frozen.description}, including: "
        + ", ".join(frozen_tests)
        + ".\nIf you think a test itself is wrong, say so in unresolved_issues "
        "instead of changing it."
    )


def run_correction_loop(
    *,
    orchestrator,
    task,
    architecture,
    pilot_root,
    first_result,
    branch,
    backend_agent,
    git_agent,
    build_project_context,
    save_proposal,
    run_tests=run_task_tests,
    prepare_environment=None,
    tests_generated=None,
    max_fix_attempts=MAX_FIX_ATTEMPTS,
    frozen=BACKEND_TESTS,
    suites=None,
):
    """Run the tests, allow one fix, run them again, and return the report.

    build_project_context(pilot_root) -> dict: current files on the branch.
    save_proposal(result, label) -> (patch_path, report_path): saves a fix proposal.
    prepare_environment() -> EnvironmentResult: the pilot's own Python with its
        approved packages; checked before every test run, because a fix may
        change requirements.txt. None = use the workflow's Python (tests only).
    tests_generated: the tests to run; by default the agent's own tests_added.
    max_fix_attempts: 0 = only re-run the tests (no Gemini request).
    frozen: which files are tests (backend: tests/; frontend: *.test.* files).
    suites: I17 TestSuites; runs the regression tests at the end and freezes
        the test files of every group during a fix. None = task tests only.
    """

    task_id = task["task_id"]
    tests_generated = list(first_result.tests_added if tests_generated is None else tests_generated)
    tests_run = [path for path in tests_generated if (pilot_root / path).is_file()]
    environment = []
    usages = []  # one entry per Gemini request of a fix attempt
    ownership = suites.ownership(git_agent, task_id) if suites else None
    is_frozen = suites.freeze_check(ownership, False) if suites else frozen.is_test

    def report(runs, fixes, final_result):
        return CorrectionLoopReport(
            **regression_fields(suites, ownership, orchestrator, task, pilot_root, architecture,
                                tests_run, bool(runs) or final_result == "no_tests"),
            task_id=task_id,
            branch=branch,
            tests_generated=tests_generated,
            tests_run=tests_run,
            environment=environment,
            validation=validate_branch(git_agent, pilot_root, committed_fixes(fixes), frozen),
            runs=runs,
            fix_attempts=fixes,
            final_result=final_result,
            decision="ready_for_review" if final_result == "passed" else "needs_revision",
            llm_usage=sum_llm_usage(usages),
        )

    # Without tests there is no evidence; the human sees that at H3.
    if not tests_run:
        return report([], [], "no_tests")

    def run_once(attempt):
        """Prepare the environment, then run the tests. None = environment not ready."""
        python = None
        if prepare_environment is not None:
            check = prepare_environment()
            environment.append(check)
            if check.status != "ready":
                return None
            python = check.python
        evidence = run_tests(
            orchestrator, task, pilot_root, tests_run,
            architecture=architecture, python_executable=python,
        )
        return summarize_run(evidence, attempt)

    first_run = run_once(0)
    if first_run is None:
        return report([], [], "environment_not_ready")

    runs = [first_run]
    fixes = []

    for attempt in range(1, max_fix_attempts + 1):
        if runs[-1].passed:
            break

        work_package = orchestrator.delegate_task(
            task,
            architecture=architecture,
            project_context=build_project_context(pilot_root),
        )
        instructions = work_package["instructions"]
        # The human's --feedback (saved in the first report) still applies to the fix;
        # the CORRECTION REQUEST with its frozen-tests rule follows it unchanged.
        feedback = getattr(first_result, "human_feedback_initial", None)
        if feedback:
            instructions = initial_feedback_instructions(instructions, feedback)
        work_package["instructions"] = fix_instructions(instructions, branch, runs[-1], tests_run, frozen)

        try:
            fix = backend_agent.create_patch(work_package)
        except Exception as error:
            usages.append(agent_usage(backend_agent))
            fixes.append(FixAttempt(attempt=attempt, outcome="failed", detail=f"No fix proposal: {error}"))
            break

        usages.append(agent_usage(backend_agent, fix))
        patch_path, report_path = save_proposal(fix, f"fix{attempt}_")
        declared = [item.path for item in fix.changed_files]

        try:
            commit = git_agent.commit_fix_on_current_branch(
                task_id, patch_path, declared, fix.summary.split(". ")[0][:60],
                record_paths=[patch_path, report_path], frozen_prefixes=(), frozen_check=is_frozen,
            )
        except FrozenFilesError as error:
            # Keep the rejected proposal as evidence (a real failure case).
            git_agent.commit_records(task_id, [patch_path, report_path], "Record a rejected fix proposal")
            fixes.append(FixAttempt(attempt=attempt, outcome="rejected_frozen_tests", detail=str(error), patch_path=str(patch_path)))
            break
        except PilotGitError as error:
            git_agent.commit_records(task_id, [patch_path, report_path], "Record a fix proposal that could not be applied")
            fixes.append(FixAttempt(attempt=attempt, outcome="failed", detail=str(error), patch_path=str(patch_path)))
            break

        fixes.append(FixAttempt(
            attempt=attempt, outcome="committed", detail=fix.summary,
            patch_path=str(patch_path), code_commit=commit.code_commit,
        ))
        next_run = run_once(attempt)
        if next_run is None:
            return report(runs, fixes, "environment_not_ready")
        runs.append(next_run)

    return report(runs, fixes, "passed" if runs[-1].passed else "failed")


def initial_feedback_instructions(base_instructions, feedback):
    """--feedback: the human's instruction for the FIRST request.

    Added to the instructions the same way as the H3 revise feedback, and
    labelled as the human's, so the agent can tell it from the Orchestrator's text.
    """
    return (
        f"{base_instructions}\n\n"
        "INSTRUCTION FROM THE HUMAN (given before this attempt)\n"
        f"The human gave this feedback for this task:\n{feedback}\n\n"
        "Follow it together with the task and the architecture."
    )


def revision_instructions(
    base_instructions, branch, feedback, last_run, tests_may_change, test_files, frozen=BACKEND_TESTS, ownership=None
):
    """The human's H3 feedback, plus the latest test evidence, for the agent."""
    if tests_may_change and ownership is not None:
        # I17: only this task's own test files (and new ones) may change.
        others = ownership.others
        rule = (
            "The human ALLOWED changes to this task's OWN test files only: "
            + (", ".join(ownership.own) or "none yet") + ". You may also add new test files.\n"
            + ("Test files of other tasks stay FROZEN: " + ownership.describe(sorted(others)) + "." if others else "")
        )
    elif tests_may_change:
        rule = "The human ALLOWED changes to test files for this revision."
    else:
        rule = f"The tests are FROZEN: do not change {frozen.description}, including: " + ", ".join(test_files) + "."
    evidence = (
        f"Latest test command: {last_run.command}\nExit code: {last_run.exit_code}\n"
        f"End of the test output:\n{last_run.output_tail}"
        if last_run else "No test run is available."
    )
    return (
        f"{base_instructions}\n\n"
        "REVISION REQUEST FROM THE HUMAN REVIEWER (H3)\n"
        f"Your work is committed on branch {branch}. The human chose 'revise' with this feedback:\n"
        f"{feedback}\n\n{evidence}\n\n{rule}\n"
        "Change only what the feedback asks for. The existing files in the project context "
        "are the current state of the branch."
    )


def run_revision(
    *,
    orchestrator,
    task,
    architecture,
    pilot_root,
    branch,
    feedback,
    tests_may_change,
    tests_generated,
    last_run,
    backend_agent,
    git_agent,
    build_project_context,
    save_proposal,
    prepare_environment,
    run_tests=run_task_tests,
    frozen=BACKEND_TESTS,
    suites=None,
):
    """One revision after an H3 "revise": the agent changes, commits, and re-tests.

    suites: I17 TestSuites (task ownership, regression tests). None = the old rules.
    """

    task_id = task["task_id"]
    tests_run = [path for path in tests_generated if (pilot_root / path).is_file()]
    environment, runs, fixes, usages = [], [], [], []
    ownership = suites.ownership(git_agent, task_id) if suites else None

    def report(final_result):
        return CorrectionLoopReport(
            **regression_fields(suites, ownership, orchestrator, task, pilot_root, architecture,
                                tests_run, bool(runs) or final_result == "no_tests"),
            task_id=task_id, branch=branch, tests_generated=tests_generated, tests_run=tests_run,
            environment=environment,
            validation=validate_branch(git_agent, pilot_root, committed_fixes(fixes), frozen),
            runs=runs, fix_attempts=fixes, final_result=final_result,
            decision="ready_for_review" if final_result == "passed" else "needs_revision",
            trigger="h3_revise", human_feedback=feedback, tests_may_change=tests_may_change,
            llm_usage=sum_llm_usage(usages),
        )

    work_package = orchestrator.delegate_task(
        task, architecture=architecture, project_context=build_project_context(pilot_root)
    )
    work_package["instructions"] = revision_instructions(
        work_package["instructions"], branch, feedback, last_run, tests_may_change, tests_run, frozen, ownership
    )
    if suites:
        is_frozen = suites.freeze_check(ownership, tests_may_change)
    else:
        is_frozen = None if tests_may_change else frozen.is_test

    try:
        revision = backend_agent.create_patch(work_package)
    except Exception as error:
        usages.append(agent_usage(backend_agent))
        fixes.append(FixAttempt(attempt=1, outcome="failed", detail=f"No revision proposal: {error}"))
        return report("failed")

    usages.append(agent_usage(backend_agent, revision))
    patch_path, report_path = save_proposal(revision, "revise1_")
    declared = [item.path for item in revision.changed_files]
    try:
        commit = git_agent.commit_fix_on_current_branch(
            task_id, patch_path, declared, "H3 revision: " + revision.summary.split(". ")[0][:50],
            record_paths=[patch_path, report_path],
            frozen_prefixes=(),
            frozen_check=is_frozen,
        )
    except FrozenFilesError as error:
        git_agent.commit_records(task_id, [patch_path, report_path], "Record a rejected revision proposal")
        detail = str(error)
        foreign = [path for path in declared if ownership and path in ownership.others]
        if tests_may_change and foreign:
            detail += f" (test files of other tasks: {ownership.describe(foreign)})"
        fixes.append(FixAttempt(attempt=1, outcome="rejected_frozen_tests", detail=detail, patch_path=str(patch_path)))
        return report("failed")
    except PilotGitError as error:
        git_agent.commit_records(task_id, [patch_path, report_path], "Record a revision proposal that could not be applied")
        fixes.append(FixAttempt(attempt=1, outcome="failed", detail=str(error), patch_path=str(patch_path)))
        return report("failed")

    fixes.append(FixAttempt(attempt=1, outcome="committed", detail=revision.summary,
                            patch_path=str(patch_path), code_commit=commit.code_commit))

    # The revision may have added or changed tests (if allowed), so look again.
    if suites:
        # I17: the task's own tests of its group, also those merged by an earlier approved attempt.
        ownership = suites.ownership(git_agent, task_id)
        tests_run[:] = suites.own_tests(ownership, frozen, pilot_root)
    else:
        tests_run[:] = [path for path in frozen.on_branch(git_agent) if (pilot_root / path).is_file()]
    if not tests_run:
        return report("no_tests")

    check = prepare_environment()
    environment.append(check)
    if check.status != "ready":
        return report("environment_not_ready")

    evidence = run_tests(orchestrator, task, pilot_root, tests_run,
                         architecture=architecture, python_executable=check.python)
    runs.append(summarize_run(evidence, 1))
    return report("passed" if runs[-1].passed else "failed")
