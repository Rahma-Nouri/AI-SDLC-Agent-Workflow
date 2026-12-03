"""P3.1c-prep (#70): --feedback for the first agent request, and attempt numbers
that count merged or rejected attempts too. Temporary folders and fake Gemini only."""

import json
import shutil

import pytest

import main as workflow_main
from agents.backend_developer import BackendDeveloperAgent
from agents.pilot_git_agent import PilotGitAgent
from test_backend_any_task import FakeClient, ReadyEnvironment, answers, make_backend_repo, model_answer
from test_frontend_agent import GateOrchestrator, approve_h2  # noqa: F401 (approve_h2 is a fixture)
from test_frontend_agent import frontend_agent, make_frontend_repo
from test_pilot_git_agent import git, make_pilot_repo

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

FEEDBACK = "Use the real pypdf, add it to requirements.txt, and remove the fallback."
LABEL = "INSTRUCTION FROM THE HUMAN"


def run_backend(repo, feedback=None):
    client = FakeClient(model_answer())
    outcome = workflow_main.run_backend_patch(
        repo, GateOrchestrator(), "T2", agent=BackendDeveloperAgent(client=client, model="test-model"),
        git_agent=PilotGitAgent(repo), environment=ReadyEnvironment(), ask=answers("yes"), feedback=feedback,
    )
    return outcome, client.requests[0]["contents"]


# --- Feature A: --feedback ----------------------------------------------------

def test_feedback_reaches_the_prompt_and_is_saved_in_the_report(tmp_path, approve_h2, capsys):
    repo = make_backend_repo(tmp_path)

    outcome, prompt = run_backend(repo, feedback=FEEDBACK)

    assert f"{LABEL} (given before this attempt)\nThe human gave this feedback for this task:\n{FEEDBACK}" in prompt
    report = json.loads(outcome["report_path"].read_text(encoding="utf-8"))
    assert report["human_feedback_initial"] == FEEDBACK
    # Shown to the human before the "yes".
    assert FEEDBACK in capsys.readouterr().out


def test_no_feedback_leaves_the_prompt_unchanged(tmp_path, approve_h2):
    repo = make_backend_repo(tmp_path)

    outcome, prompt = run_backend(repo)

    assert LABEL not in prompt
    report = json.loads(outcome["report_path"].read_text(encoding="utf-8"))
    assert report["human_feedback_initial"] is None


def test_frontend_patch_takes_the_same_feedback(tmp_path, approve_h2):
    repo = make_frontend_repo(tmp_path)
    agent = frontend_agent()

    outcome = workflow_main.run_frontend_patch(
        repo, GateOrchestrator(), "T7", agent=agent, git_agent=PilotGitAgent(repo), feedback="Call the real API."
    )

    assert f"{LABEL} (given before this attempt)" in agent.client.requests[0]["contents"]
    report = json.loads(outcome["report_path"].read_text(encoding="utf-8"))
    assert report["human_feedback_initial"] == "Call the real API."


def test_feedback_without_a_patch_command_is_refused():
    with pytest.raises(SystemExit):
        workflow_main.main(["--h3-review", "--feedback", "text"])


# --- Feature B: attempt numbers -----------------------------------------------

def write_h3_record(repo, task_id, branch, decision, stamp="20261108_015438_582429"):
    folder = repo / "outputs" / "approvals"
    folder.mkdir(parents=True, exist_ok=True)
    record = {"gate": "H3", "task_id": task_id, "branch": branch, "decision": decision}
    (folder / f"{task_id}_H3_{decision}_{stamp}.json").write_text(json.dumps(record), encoding="utf-8")


def test_a_merged_attempt_whose_branch_is_deleted_still_counts(tmp_path):
    repo, _ = make_pilot_repo(tmp_path)
    # Like pilot/main today: agent/T2-attempt-1 was merged and deleted; only its H3 record is left.
    write_h3_record(repo, "T2", "agent/T2-attempt-1", "approve")
    assert git(repo, "branch", "--list", "agent/*") == ""

    agent = PilotGitAgent(repo)

    assert agent.next_branch_name("T2") == "agent/T2-attempt-2"
    # Other roles and other tasks keep their own numbers (T2_ does not match T20).
    assert agent.next_branch_name("T2", "frontend") == "agent/T2-frontend-attempt-1"
    assert agent.next_branch_name("T20") == "agent/T20-attempt-1"


def test_rejected_frontend_and_docs_attempts_count_too(tmp_path):
    repo, _ = make_pilot_repo(tmp_path)
    write_h3_record(repo, "T7", "agent/T7-frontend-attempt-1", "approve", "20261107_225110_722860")
    write_h3_record(repo, "T7", "agent/T7-frontend-attempt-2", "reject", "20261110_100000_000000")
    write_h3_record(repo, "T1", "agent/T1-docs-attempt-1", "approve")

    agent = PilotGitAgent(repo)

    assert agent.next_branch_name("T7", "frontend") == "agent/T7-frontend-attempt-3"
    assert agent.next_branch_name("T1", "docs") == "agent/T1-docs-attempt-2"
    assert agent.next_branch_name("T1") == "agent/T1-attempt-1"  # a docs record is not a backend attempt


def test_a_live_branch_still_counts(tmp_path):
    repo, _ = make_pilot_repo(tmp_path)
    git(repo, "branch", "agent/T2-attempt-2")

    assert PilotGitAgent(repo).next_branch_name("T2") == "agent/T2-attempt-3"
