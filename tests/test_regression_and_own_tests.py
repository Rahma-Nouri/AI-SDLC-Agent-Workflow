"""I17 (#93): regression tests, task ownership of test files ([Tn] rule), and
which report H3 shows as evidence. Fake runners and temporary git repos only."""

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

import main as workflow_main
from agents.agent_contracts import LlmUsage
from agents.backend_developer import BackendDeveloperAgent
from agents.correction_loop import BACKEND_TESTS, CorrectionLoopReport, FixAttempt, TestRunSummary, frontend_tests
from agents.frontend_environment import FrontendEnvironment
from agents.h3_review import later_attempts_note, h3_evidence
from agents.pilot_environment import EnvironmentResult
from agents.pilot_git_agent import PilotGitAgent
from agents.regression import TestGroup, TestOwnership, TestSuites
from test_backend_any_task import CODE, TEST, TEST_TEXT, ReadyEnvironment, answers, make_backend_repo, model_answer
from test_frontend_agent import GateOrchestrator, approve_h2  # noqa: F401 (approve_h2 is a fixture)
from test_h3_revise_any_task import BUGGY, FIXED, STILL_BUGGY, FakeGitHub, UsageClient
from test_pilot_git_agent import git

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

UI = "pilot/app/frontend"
UI_TEST = f"{UI}/src/components/PracticeExamView.test.tsx"
T1_TEST = "tests/test_backend_database.py"


# --- fakes -------------------------------------------------------------------

def env(status="ready", detail="ok"):
    return lambda: EnvironmentResult(status=status, python="py" if status == "ready" else None,
                                     packages=[], installed_now=False, detail=detail)


class FakeRunner:
    """Records which files each run got; fails when a failing file is among them."""

    def __init__(self, failing=()):
        self.calls, self.failing = [], set(failing)

    def __call__(self, orchestrator, task, pilot_root, paths, architecture=None, python_executable=None):
        self.calls.append(list(paths))
        passed = not self.failing & set(paths)
        check = {"command": "run " + " ".join(paths), "exit_code": 0 if passed else 1, "passed": passed, "output": "out"}
        return {"testing_result": {"checks": [check]}}


def suites(backend_runner=None, frontend_runner=None, backend_env=None, frontend_env=None):
    return TestSuites([
        TestGroup("pytest", BACKEND_TESTS, backend_runner or FakeRunner(), backend_env or env()),
        TestGroup("Vitest", frontend_tests(UI), frontend_runner or FakeRunner(), frontend_env or env()),
    ])


def touch(root, *paths):
    for path in paths:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("x\n", encoding="utf-8")


OWNERS = {TEST: "T2", T1_TEST: "T1", UI_TEST: "T7", "tests/test_old.py": "?"}


# --- ownership and freezing ----------------------------------------------------

def test_own_and_other_tests_follow_the_owners():
    ownership = TestOwnership("T2", OWNERS)
    assert ownership.own == [TEST]
    assert ownership.others == {T1_TEST: "T1", UI_TEST: "T7", "tests/test_old.py": "?"}
    assert ownership.describe([T1_TEST, UI_TEST]) == f"{T1_TEST} (T1), {UI_TEST} (T7)"


def test_allowed_test_changes_freeze_only_other_tasks_test_files():
    check = suites().freeze_check(TestOwnership("T2", OWNERS), tests_may_change=True)
    assert not check(TEST)  # own file
    assert not check("tests/test_new_t2.py")  # a new file
    assert check(T1_TEST) and check(UI_TEST) and check("tests/test_old.py")


def test_frozen_tests_cover_backend_and_frontend_test_files():
    check = suites().freeze_check(TestOwnership("T2", OWNERS), tests_may_change=False)
    assert check(TEST) and check(T1_TEST) and check(UI_TEST)  # a backend fix may not touch the Vitest test either
    assert not check("pilot/app/backend/parser.py") and not check(f"{UI}/src/test/setup.ts")


@needs_git
def test_owner_is_the_tn_commit_on_pilot_main_or_the_branch_that_added_it(tmp_path):
    repo = tmp_path / "pilot"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "pilot/main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    for subject, path in (("initial import", "tests/test_old.py"), ("[T1] Add the database", T1_TEST),
                          ("[T7] Add the exam view", UI_TEST), ("[T2] First attempt", TEST)):
        touch(repo, path)
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", subject)
    git(repo, "checkout", "-q", "-b", "agent/T2-attempt-2")
    (repo / T1_TEST).write_text("changed\n", encoding="utf-8")  # changing a file does not make it T2's
    touch(repo, "tests/test_parser_extra.py", f"{UI}/src/test/setup.ts")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "[T2] Second attempt")

    ownership = suites().ownership(PilotGitAgent(repo), "T2")

    assert ownership.owners == {
        T1_TEST: "T1", UI_TEST: "T7", TEST: "T2", "tests/test_old.py": "?", "tests/test_parser_extra.py": "T2",
    }
    # TEST was merged by an earlier approved T2 attempt: still a task test of T2.
    assert suites().own_tests(ownership, BACKEND_TESTS, repo) == [TEST, "tests/test_parser_extra.py"]


# --- regression runs -------------------------------------------------------------

def test_regression_runs_every_other_test_file_per_group(tmp_path):
    touch(tmp_path, TEST, T1_TEST, UI_TEST)
    backend, frontend = FakeRunner(), FakeRunner()

    fields = suites(backend, frontend).run_regression(None, {"task_id": "T2"}, tmp_path, None, [TEST],
                                                       TestOwnership("T2", OWNERS))

    assert backend.calls == [[T1_TEST]] and frontend.calls == [[UI_TEST]]  # never the task's own test
    assert fields["regression_tests"] == [T1_TEST, UI_TEST]
    assert fields["regression_owners"] == {T1_TEST: "T1", UI_TEST: "T7"}
    assert fields["regression_result"] == "passed" and fields["regression_not_run"] == []


def test_a_failing_regression_file_makes_the_result_failed(tmp_path):
    touch(tmp_path, TEST, T1_TEST, UI_TEST)
    fields = suites(FakeRunner(failing=[T1_TEST])).run_regression(
        None, {"task_id": "T2"}, tmp_path, None, [TEST], TestOwnership("T2", OWNERS))
    assert fields["regression_result"] == "failed"
    assert [run.passed for run in fields["regression_runs"]] == [False, True]


def test_vitest_is_not_run_and_warned_when_the_frontend_environment_is_missing(tmp_path):
    touch(tmp_path, TEST, T1_TEST, UI_TEST)
    frontend = FakeRunner()
    missing = env("failed", "frontend environment not ready: node_modules is missing")

    fields = suites(frontend_runner=frontend, frontend_env=missing).run_regression(
        None, {"task_id": "T2"}, tmp_path, None, [TEST], TestOwnership("T2", OWNERS))

    assert frontend.calls == []
    assert fields["regression_not_run"] == [f"Vitest: {UI_TEST} (T7) not run - frontend environment not ready: node_modules is missing"]
    assert fields["regression_result"] == "passed"  # the backend part ran and passed; the warning stays


def test_no_other_test_files_gives_none(tmp_path):
    touch(tmp_path, TEST)
    fields = suites().run_regression(None, {"task_id": "T2"}, tmp_path, None, [TEST], TestOwnership("T2", {TEST: "T2"}))
    assert fields["regression_result"] == "none" and fields["regression_runs"] == []


def test_frontend_environment_check_never_installs(tmp_path):
    (tmp_path / UI).mkdir(parents=True)
    (tmp_path / UI / "package.json").write_text('{"devDependencies": {"vitest": "2.1.9"}}', encoding="utf-8")
    (tmp_path / ".gitignore").write_text("node_modules\ndist\n", encoding="utf-8")
    calls = []

    result = FrontendEnvironment(tmp_path, UI, ask=lambda _p: pytest.fail("asked"),
                                 runner=lambda *a, **k: calls.append(a)).ready_without_install()

    assert result.status == "failed" and "node_modules is missing" in result.detail
    assert calls == [] and not (tmp_path / UI / "node_modules").exists()


# --- H3 evidence -------------------------------------------------------------------

def loop_report(final, runs=(), detail=None, error=None, code_commit=None):
    fixes = [FixAttempt(attempt=1, outcome="failed" if not code_commit else "committed",
                        detail=detail or "x", code_commit=code_commit)] if detail or code_commit else []
    usage = LlmUsage(requests=1, prompt_tokens=None, output_tokens=None, total_tokens=None, error=error) if error else None
    return CorrectionLoopReport(
        task_id="T2", branch="agent/T2-attempt-2", tests_generated=[TEST], tests_run=[TEST],
        runs=[TestRunSummary(attempt=1, command="pytest", exit_code=0 if passed else 1, passed=passed, output_tail="")
              for passed in runs],
        fix_attempts=fixes, final_result=final, decision="ready_for_review" if final == "passed" else "needs_revision",
        trigger="h3_revise", llm_usage=usage,
    )


def save_reports(root, *reports):
    folder = root / "outputs" / "test_results"
    folder.mkdir(parents=True)
    names = []
    for index, report in enumerate(reports):
        name = f"T2_h3_revise_20261203_13{index:02d}00_000000.json"
        (folder / name).write_text(report.model_dump_json(), encoding="utf-8")
        names.append(f"outputs/test_results/{name}")
    return names


def test_h3_uses_the_newest_report_with_a_real_test_run_and_lists_later_failures(tmp_path):
    names = save_reports(
        tmp_path,
        loop_report("passed", runs=[True]),
        loop_report("failed", detail="No revision proposal: 503 UNAVAILABLE. {...}"),  # before I16
        loop_report("failed", detail="No revision proposal: external: Gemini 503 (not an agent failure): ..."),
        loop_report("failed", detail="No revision proposal: ...", error="429"),  # I16 usage record
    )

    report, later = h3_evidence(tmp_path, names)

    assert report.final_result == "passed" and len(later) == 3
    assert later_attempts_note(later) == "3 later attempts failed before any test: 503, 503, 429 (external)"


def test_a_later_commit_without_a_test_run_stays_the_evidence(tmp_path):
    names = save_reports(tmp_path, loop_report("passed", runs=[True]),
                         loop_report("environment_not_ready", code_commit="abc123"))
    report, later = h3_evidence(tmp_path, names)
    assert report.final_result == "environment_not_ready" and later == []  # changed code, untested


def test_mixed_later_reasons_mark_only_the_external_ones():
    later = [loop_report("failed", detail="The fix tried to change frozen test files: x"),
             loop_report("failed", error="503")]
    later[0].fix_attempts[0].outcome = "rejected_frozen_tests"
    assert later_attempts_note(later) == "2 later attempts failed before any test: rejected_frozen_tests, 503 (external)"


# --- end to end on a temporary pilot (fake Gemini, real git, temp tests) -------------

class RegressionReadyEnvironment(ReadyEnvironment):
    """The pilot .venv is 'installed' (this Python): regression tests may run, nothing is installed."""

    def ready_without_install(self):
        return self.prepare()


def make_t2_with_tagged_t1(tmp_path):
    """pilot/main with T1's (failing) test added by a [T1] commit; agent/T2-attempt-1 waits for H3."""
    repo = make_backend_repo(tmp_path)
    (repo / "tests").mkdir()
    (repo / T1_TEST).write_text("def test_t1():\n    assert False, 'T1 broke'\n", encoding="utf-8", newline="\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "[T1] Merge agent/T1-attempt-1 after the human's H3 approval")

    client = UsageClient(model_answer({CODE: BUGGY, TEST: TEST_TEXT}), model_answer({CODE: STILL_BUGGY}))
    workflow_main.run_backend_patch(
        repo, GateOrchestrator(), "T2", agent=BackendDeveloperAgent(client=client, model="test-model"),
        git_agent=PilotGitAgent(repo), environment=RegressionReadyEnvironment(), ask=answers("yes"),
    )
    return repo


def h3(repo, *replies, revision_answer=None):
    client = UsageClient(*([revision_answer] if revision_answer else []))
    return workflow_main.run_h3_review_command(
        repo, GateOrchestrator(), git_agent=PilotGitAgent(repo), environment=RegressionReadyEnvironment(),
        backend_agent=BackendDeveloperAgent(client=client, model="test-model"),
        github_client=FakeGitHub(), ask=answers(*replies),
    )


@needs_git
def test_loop_and_revision_run_t1_as_a_regression_test_and_h3_asks_twice(tmp_path, approve_h2, capsys):
    repo = make_t2_with_tagged_t1(tmp_path)
    loop = json.loads(next((repo / "outputs" / "test_results").glob("T2_correction_loop_*.json")).read_text(encoding="utf-8"))
    assert loop["tests_run"] == [TEST]  # task tests: T2's own only
    assert loop["regression_tests"] == [T1_TEST] and loop["regression_owners"] == {T1_TEST: "T1"}
    assert loop["regression_result"] == "failed" and len(loop["fix_attempts"]) == 1  # no extra fix for it

    revision = h3(repo, "revise", "Refuse empty documents", "no", revision_answer=model_answer({CODE: FIXED}))["revision_report"]
    assert revision.final_result == "passed" and revision.tests_run == [TEST]
    assert revision.regression_result == "failed"
    capsys.readouterr()

    outcome = h3(repo, "approve", "cancel")

    screen = capsys.readouterr().out
    assert f"Task tests (T2): {TEST}" in screen
    assert f"- {T1_TEST} (T1)" in screen and "Regression tests (other committed test files): failed" in screen
    assert f"The regression tests did NOT pass: {T1_TEST} (T1)." in screen
    assert "The latest tests did NOT pass." not in screen  # the task tests passed
    assert outcome["decision"] == "cancelled"


@needs_git
def test_allowed_test_changes_may_not_touch_another_tasks_test(tmp_path, approve_h2):
    repo = make_t2_with_tagged_t1(tmp_path)
    t1_before = (repo / T1_TEST).read_text(encoding="utf-8")
    fixed_t1 = "def test_t1():\n    assert True\n"

    revision = h3(repo, "revise", "Make everything green", "yes",
                  revision_answer=model_answer({CODE: FIXED, TEST: TEST_TEXT + "\n", T1_TEST: fixed_t1}))["revision_report"]

    (fix,) = revision.fix_attempts
    assert fix.outcome == "rejected_frozen_tests"
    assert f"(test files of other tasks: {T1_TEST} (T1))" in fix.detail
    assert (repo / T1_TEST).read_text(encoding="utf-8") == t1_before
    assert revision.runs == [] and revision.regression_result is None  # nothing changed, nothing re-run
