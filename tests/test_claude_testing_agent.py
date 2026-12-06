"""W2 (#96): the Claude Testing Agent. A fake runner stands in for `claude -p`;
no test ever calls the real claude command. Temporary git repos only."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import agents.claude_testing_agent as claude_agent
import main as workflow_main
from agents.claude_testing_agent import (
    CLAUDE_ARGS,
    ClaudeTestingAgent,
    ClaudeTestingError,
    clean_code,
    parse_usage,
    read_pytest_result,
)
from agents.claude_testing_agent import default_runner as REAL_DEFAULT_RUNNER
from agents.pilot_environment import EnvironmentResult
from agents.pilot_git_agent import PilotGitAgent
from test_backend_any_task import CODE, CODE_TEXT, TEST, TEST_TEXT, answers, make_backend_repo, run_backend
from test_frontend_agent import GateOrchestrator, approve_h2  # noqa: F401 (approve_h2 is a fixture)
from test_h3_revise_any_task import FakeGitHub
from test_pilot_git_agent import git

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

BRANCH = "agent/T2-attempt-1"
RECORDS = "outputs/independent_tests"

# What a careful independent tester could write: one test passes, one finds a "bug".
GOOD_AND_BAD = '''
from pilot.app.backend.parser import extract_text


def test_plain_text_is_extracted():
    # Criterion 1: plain text is extracted
    assert extract_text(b"Question 1") == "Question 1"


def test_utf8_bom_is_removed():
    # Criterion 1: a UTF-8 BOM must not reach the text
    assert extract_text("\\ufeffQuestion".encode("utf-8")) == "Question", "BOM kept"
'''


def claude_json(result, **overrides):
    data = {
        "type": "result", "subtype": "success", "is_error": False, "api_error_status": None,
        "duration_ms": 84200, "num_turns": 1, "result": result, "total_cost_usd": 0.2134,
        "usage": {"input_tokens": 1200, "cache_creation_input_tokens": 20000,
                  "cache_read_input_tokens": 10000, "output_tokens": 4100},
        "modelUsage": {"claude-sonnet-5-5": {"inputTokens": 1200}},
    }
    data.update(overrides)
    return json.dumps(data)


class FakeClaude:
    """Records every call; answers like `claude -p --output-format json`."""

    def __init__(self, stdout="", returncode=0, stderr="", error=None):
        self.stdout, self.returncode, self.stderr, self.error = stdout, returncode, stderr, error
        self.calls = []

    def __call__(self, args, input_text, cwd, env, timeout):
        self.calls.append(SimpleNamespace(args=args, input=input_text, cwd=cwd, env=env, timeout=timeout,
                                          cwd_files=os.listdir(cwd)))
        if self.error:
            raise self.error
        return SimpleNamespace(returncode=self.returncode, stdout=self.stdout, stderr=self.stderr)


class InstalledEnvironment:
    """The pilot .venv is 'installed' (this Python); nothing is ever installed."""

    def prepare(self):
        return self.ready_without_install()

    def ready_without_install(self):
        return EnvironmentResult(status="ready", python=sys.executable, packages=["pytest"], installed_now=False, detail="test")


def waiting_t2_branch(tmp_path):
    repo = make_backend_repo(tmp_path)
    run_backend(repo)
    assert git(repo, "branch", "--show-current") == BRANCH
    return repo


def claude_tests(repo, fake, environment=None):
    agent = ClaudeTestingAgent(runner=fake, executable="claude")
    return workflow_main.run_claude_tests(
        repo, GateOrchestrator(), git_agent=PilotGitAgent(repo),
        environment=environment or InstalledEnvironment(), agent=agent,
    )


def record_files(repo):
    folder = repo / RECORDS
    return sorted(path.name for path in folder.iterdir()) if folder.is_dir() else []


# --- what Claude gets, and how it is called ---------------------------------------

def test_prompt_has_task_criteria_and_only_non_test_sources(tmp_path, approve_h2):
    repo = waiting_t2_branch(tmp_path)
    fake = FakeClaude(claude_json(GOOD_AND_BAD))

    claude_tests(repo, fake)

    prompt = fake.calls[0].input
    assert "You are an independent testing agent" in prompt
    assert 'Task T2 "Task T2": The task description.' in prompt and "1. Text is extracted." in prompt
    assert f"===== {CODE} (import it as: import pilot.app.backend.parser)" in prompt and CODE_TEXT in prompt
    assert TEST not in prompt and TEST_TEXT not in prompt  # never the code agent's own tests
    assert "outputs/" not in prompt
    assert "use only these packages and the standard library" in prompt


def test_claude_is_called_safely(tmp_path, approve_h2, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    repo = waiting_t2_branch(tmp_path)
    fake = FakeClaude(claude_json(GOOD_AND_BAD))

    claude_tests(repo, fake)

    (call,) = fake.calls  # exactly one Claude call
    assert call.args == ["claude", *CLAUDE_ARGS]
    assert CLAUDE_ARGS == ["-p", "--model", "sonnet", "--output-format", "json", "--max-turns", "2",
                           "--disallowedTools", "Bash,PowerShell,Edit,Write,NotebookEdit,WebFetch,WebSearch"]
    assert "Task T2" not in " ".join(call.args)  # the prompt goes on stdin, never as an argument
    assert "CLAUDECODE" not in call.env and call.timeout > 0
    assert call.cwd_files == [] and not Path(call.cwd).exists()  # a new empty folder, removed after
    assert repo.resolve() not in Path(call.cwd).resolve().parents


def test_default_runner_uses_utf8_stdin_and_no_shell(monkeypatch):
    seen = {}
    monkeypatch.setattr(claude_agent.subprocess, "run", lambda args, **kwargs: seen.update(args=args, **kwargs))

    # The real function (conftest replaces the module's default_runner); subprocess.run is fake.
    REAL_DEFAULT_RUNNER(["claude", "-p"], "prompt with é", "C:/tmp/x", {"A": "1"}, 60)

    assert seen["input"] == "prompt with é" and seen["encoding"] == "utf-8"
    assert seen["shell"] is False and seen["cwd"] == "C:/tmp/x" and seen["timeout"] == 60


# --- Claude not available ------------------------------------------------------------

@pytest.mark.parametrize("missing", ["not_on_path", "cannot_start"])
def test_missing_claude_command_gives_a_clear_message(tmp_path, approve_h2, monkeypatch, capsys, missing):
    repo = waiting_t2_branch(tmp_path)
    head = git(repo, "rev-parse", "HEAD")
    if missing == "not_on_path":
        monkeypatch.setattr(claude_agent.shutil, "which", lambda _name: None)
        agent = ClaudeTestingAgent(runner=FakeClaude())
    else:
        agent = ClaudeTestingAgent(runner=FakeClaude(error=FileNotFoundError("claude")), executable="claude")

    outcome = workflow_main.run_claude_tests(repo, GateOrchestrator(), git_agent=PilotGitAgent(repo),
                                             environment=InstalledEnvironment(), agent=agent)

    out = capsys.readouterr().out
    assert outcome is None and "Claude Testing Agent failed: The 'claude' command" in out
    assert "No records were written." in out
    assert record_files(repo) == [] and git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("fake, expected", [
    (FakeClaude(returncode=1, stderr="Invalid API key · Please run /login"), "exited with code 1: Invalid API key"),
    (FakeClaude(claude_json("API Error: 401", is_error=True, subtype="error", api_error_status=401)),
     "api_error_status 401"),
    (FakeClaude("not json at all"), "did not answer with JSON"),
])
def test_not_logged_in_or_error_json_is_reported(tmp_path, approve_h2, monkeypatch, capsys, fake, expected):
    repo = waiting_t2_branch(tmp_path)
    monkeypatch.setattr(workflow_main, "run_task_tests", lambda *a, **k: pytest.fail("tests must not run"))

    assert claude_tests(repo, fake) is None

    assert expected in capsys.readouterr().out
    assert record_files(repo) == []


# --- the answer ----------------------------------------------------------------------

def test_fenced_output_is_cleaned_and_invalid_python_is_not_run(tmp_path, approve_h2, monkeypatch):
    assert clean_code("Here you go:\n```python\nimport os\n```\nGood luck") == "import os\n"
    assert clean_code("import os\n") == "import os\n"

    repo = waiting_t2_branch(tmp_path)
    monkeypatch.setattr(workflow_main, "run_task_tests", lambda *a, **k: pytest.fail("invalid code must not run"))

    outcome = claude_tests(repo, FakeClaude(claude_json("```python\ndef test_x(:\n    pass\n```")))

    report = outcome["report"]
    assert report.status == "invalid_output" and "not valid Python" in report.detail
    assert outcome["test_path"].read_text(encoding="utf-8") == "def test_x(:\n    pass\n"  # saved anyway
    assert outcome["committed"] and git(repo, "status", "--porcelain") == ""


def test_generated_tests_are_saved_as_records_and_run_once(tmp_path, approve_h2, capsys):
    repo = waiting_t2_branch(tmp_path)

    outcome = claude_tests(repo, FakeClaude(claude_json("```python" + GOOD_AND_BAD + "```")))

    report = outcome["report"]
    test_name, report_name = outcome["test_path"].name, outcome["report_path"].name
    assert test_name.startswith("T2_") and test_name.endswith("_claude_tests.py")  # not *_test.py
    assert report_name.startswith("T2_") and report_name.endswith("_report.json")
    assert (report.status, report.passed, report.failed, report.errors) == ("failed", 1, 1, 0)
    (failing,) = report.failing_tests
    assert failing.name == "test_utf8_bom_is_removed" and "BOM kept" in failing.error
    assert report.model == "claude-sonnet-5-5" and report.cost_usd_list_equivalent == 0.2134
    assert report.usage.prompt_tokens == 31200 and report.usage.output_tokens == 4100
    assert report.source_files == [CODE]

    # Both records committed on the branch, by the branch's agent, with a [T2] title.
    saved = json.loads((repo / RECORDS / report_name).read_text(encoding="utf-8"))
    assert saved["status"] == "failed" and saved["failing_tests"][0]["name"] == "test_utf8_bom_is_removed"
    assert git(repo, "log", "-1", "--format=%an | %s") == \
        "AI-SDLC Backend Agent | [T2] Record the independent tests (Claude Testing Agent)"
    assert sorted(git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()) == \
        sorted([f"{RECORDS}/{report_name}", f"{RECORDS}/{test_name}"])
    assert git(repo, "status", "--porcelain") == "" and git(repo, "branch", "--show-current") == BRANCH

    out = capsys.readouterr().out
    assert "Claude Testing Agent answered in" in out
    assert "(claude-sonnet-5-5, 31,200 -> 4,100 tokens, list-price equivalent $0.21, not billed on Pro)" in out


def test_independent_tests_are_not_regression_or_owned_tests(tmp_path, approve_h2):
    repo = waiting_t2_branch(tmp_path)
    outcome = claude_tests(repo, FakeClaude(claude_json(GOOD_AND_BAD)))
    test_file = outcome["report"].test_file

    snapshot = json.loads((repo / "outputs" / "approved_context" / "current_approved_context.json").read_text(encoding="utf-8"))
    suites = workflow_main.test_suites(repo, snapshot)
    assert not suites.is_test(test_file)
    assert test_file not in suites.ownership(PilotGitAgent(repo), "T2").owners
    assert suites.test_files(PilotGitAgent(repo)) == [TEST]


def test_collection_error_is_reported_as_error(tmp_path, approve_h2):
    repo = waiting_t2_branch(tmp_path)
    code = "import not_a_real_package_xyz\n\n\ndef test_x():\n    # Criterion 1: x\n    assert True\n"

    report = claude_tests(repo, FakeClaude(claude_json(code)))["report"]

    assert report.status == "error" and report.errors == 1
    assert "not_a_real_package_xyz" in report.output_tail


def test_a_test_writing_into_the_pilot_stops_before_commit(tmp_path, approve_h2, capsys):
    repo = waiting_t2_branch(tmp_path)
    head = git(repo, "rev-parse", "HEAD")
    code = "from pathlib import Path\n\n\ndef test_x():\n    # Criterion 1: x\n    Path('stray.pdf').write_bytes(b'x')\n"

    outcome = claude_tests(repo, FakeClaude(claude_json(code)))

    assert outcome["committed"] is False and outcome["stray"] == ["stray.pdf"]
    assert "STOPPED: the independent tests changed files in the pilot workspace: stray.pdf" in capsys.readouterr().out
    assert git(repo, "rev-parse", "HEAD") == head  # nothing committed


def test_frontend_branch_is_not_supported_yet(tmp_path, approve_h2, capsys):
    repo = make_backend_repo(tmp_path)
    git(repo, "switch", "-q", "-c", "agent/T7-frontend-attempt-1")
    fake = FakeClaude(claude_json(GOOD_AND_BAD))

    assert claude_tests(repo, fake) is None

    assert "supports backend branches only so far" in capsys.readouterr().out
    assert fake.calls == [] and record_files(repo) == []


# --- H3 ------------------------------------------------------------------------------

def h3_reject(repo):
    return workflow_main.run_h3_review_command(
        repo, GateOrchestrator(), git_agent=PilotGitAgent(repo), environment=InstalledEnvironment(),
        github_client=FakeGitHub(), ask=answers("reject", "Start over"),
    )


def test_h3_shows_the_independent_tests_section(tmp_path, approve_h2, capsys):
    repo = waiting_t2_branch(tmp_path)
    claude_tests(repo, FakeClaude(claude_json(GOOD_AND_BAD)))
    capsys.readouterr()

    outcome = h3_reject(repo)

    screen = capsys.readouterr().out
    assert "Independent tests (Claude Testing Agent - not written by the code agent):" in screen
    assert "  failed: 1 passed, 1 failed, 0 errors" in screen
    assert "  - test_utf8_bom_is_removed: " in screen
    # Evidence only: the task tests passed, so no second confirmation; the decision works as before.
    assert "Type 'approve' again" not in screen and outcome["decision"] == "reject"


def test_h3_without_independent_report_says_none(tmp_path, approve_h2, capsys):
    repo = waiting_t2_branch(tmp_path)
    capsys.readouterr()

    h3_reject(repo)

    screen = capsys.readouterr().out
    assert "Independent tests (Claude Testing Agent - not written by the code agent):" in screen
    assert "  none yet (run: python main.py --claude-tests)" in screen


# --- usage -----------------------------------------------------------------------------

def test_usage_from_json_and_fallback():
    usage = parse_usage(json.loads(claude_json("x")), 84.24)
    assert (usage.requests, usage.attempts, usage.prompt_tokens, usage.output_tokens, usage.total_tokens) == \
        (1, 1, 31200, 4100, 35300)
    assert usage.duration_seconds == 84.2 and usage.error is None

    # Missing keys: None, never a guess.
    partial = parse_usage({"usage": {"input_tokens": 5, "output_tokens": 7}}, 1.0)
    assert partial.prompt_tokens is None and partial.output_tokens == 7 and partial.total_tokens is None
    assert parse_usage({}, 2.0).output_tokens is None

    generated = ClaudeTestingAgent(runner=FakeClaude(json.dumps({"result": "x", "is_error": False})),
                                   executable="claude").generate("p")
    assert generated.model is None and generated.cost_usd_list_equivalent is None
    assert "(model not reported, tokens not reported, no cost reported)" in generated.summary_line()


def test_pytest_output_is_read_into_counts_and_failures():
    output = ("FAILED outputs/independent_tests/T2_x_claude_tests.py::test_bom - AssertionError: BOM kept\n"
              "1 failed, 2 passed in 0.12s\n")
    status, passed, failed, errors, failing = read_pytest_result(output, 1)
    assert (status, passed, failed, errors) == ("failed", 2, 1, 0)
    assert failing[0].name == "test_bom" and failing[0].error == "AssertionError: BOM kept"
    assert read_pytest_result("no tests ran in 0.01s\n", 5)[0] == "error"

    # A long path: pytest leaves the message out of the summary line; the E line is used instead.
    long_output = ("____________ test_bom ____________\r\n    def test_bom():\r\n"
                   "E       AssertionError: BOM kept\r\n"
                   "FAILED outputs/independent_tests/T2_20261205_230346_458770_claude_tests.py::test_bom\r\n"
                   "1 failed in 0.1s\r\n")
    assert read_pytest_result(long_output, 1)[4][0].error == "AssertionError: BOM kept"


def test_the_conftest_guard_blocks_the_real_claude_command():
    with pytest.raises(AssertionError, match="real claude command"):
        ClaudeTestingAgent(executable="claude").generate("p")  # no runner: would be the real one


def test_timeout_is_a_clear_error():
    fake = FakeClaude(error=subprocess.TimeoutExpired("claude", 900))
    with pytest.raises(ClaudeTestingError, match="no answer within"):
        ClaudeTestingAgent(runner=fake, executable="claude").generate("p")
