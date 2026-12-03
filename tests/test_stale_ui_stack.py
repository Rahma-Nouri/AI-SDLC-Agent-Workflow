"""I8 (#84): --frontend-patch asks when the UI stack (H2b) was approved for an older
architecture. Temporary folders, fake Gemini only."""

import json
import shutil

import pytest

import main as workflow_main
from agents.h2b_ui_stack import FINGERPRINT_FIELD, architecture_fingerprint
from agents.pilot_git_agent import PilotGitAgent
from test_correction_loop import make_orchestrator
from test_frontend_agent import ARCHITECTURE, GateOrchestrator, approve_h2  # noqa: F401 (approve_h2 is a fixture)
from test_frontend_agent import frontend_agent, make_frontend_repo
from test_h2b_ui_stack import FakeArchitect, proposal_data
from test_pilot_git_agent import git

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

QUESTION = "The UI stack was approved for an older architecture."
SNAPSHOT = ("outputs", "approved_context", "current_approved_context.json")


def read_snapshot(repo):
    return json.loads(repo.joinpath(*SNAPSHOT).read_text(encoding="utf-8"))


def approve_ui_stack_at_h2b(repo):
    """The real H2b command with a fake Architect; the human approves."""
    outcome = workflow_main.run_h2b_ui_stack_command(
        repo, make_orchestrator(), architect=FakeArchitect(proposal_data()), ask=lambda _prompt: "approve"
    )
    assert outcome["decision"] == "approve"


def recording_ask(*answers):
    asked, replies = [], list(answers)

    def ask(prompt):
        asked.append(prompt)
        return replies.pop(0)

    return ask, asked


def run_patch(repo, ask):
    agent = frontend_agent()
    outcome = workflow_main.run_frontend_patch(
        repo, GateOrchestrator(), "T7", agent=agent, git_agent=PilotGitAgent(repo), ask=ask
    )
    return outcome, agent


def test_unchanged_architecture_through_the_real_flow_asks_nothing(tmp_path, approve_h2, capsys):
    # autocrlf: like the real pilot on Windows, the working file has CRLF, Git stores LF.
    repo = make_frontend_repo(tmp_path, autocrlf="true", ui_stack=False)
    architecture_file = repo / "pilot" / "architecture_design.md"
    architecture_file.write_bytes(ARCHITECTURE.replace("\n", "\r\n").encode("utf-8"))

    # H2b: the Architect sees the snapshot's (LF) architecture; its fingerprint is stored.
    approve_ui_stack_at_h2b(repo)
    snapshot = read_snapshot(repo)
    assert snapshot[FINGERPRINT_FIELD] == architecture_fingerprint(ARCHITECTURE)
    records = list((repo / "outputs" / "approvals").glob("UI-stack_H2b_approve_*.json"))
    assert json.loads(records[0].read_text(encoding="utf-8"))[FINGERPRINT_FIELD] == snapshot[FINGERPRINT_FIELD]

    # A later fresh H2 (for example in --backend-patch) refreshes the snapshot from the CRLF file.
    orchestrator = make_orchestrator()
    workflow_main.save_approved_context(
        orchestrator, repo, snapshot["plan"], snapshot["tasks"],
        workflow_main.read_text_file(architecture_file),
    )
    assert "\r\n" in read_snapshot(repo)["architecture"]  # other line endings, same content

    ask, asked = recording_ask()
    outcome, agent = run_patch(repo, ask)

    assert asked == []  # no question: the content did not change
    assert outcome["agent_commit"].branch == "agent/T7-frontend-attempt-1"
    assert len(agent.client.requests) == 1
    output = capsys.readouterr().out
    assert QUESTION not in output and "no architecture fingerprint" not in output


def make_repo_with_old_fingerprint(tmp_path):
    """The UI stack was approved for an architecture that has changed since."""
    repo = make_frontend_repo(tmp_path, ui_stack=False)
    path = repo.joinpath(*SNAPSHOT)
    snapshot = read_snapshot(repo)
    snapshot["ui_stack"] = proposal_data()
    snapshot[FINGERPRINT_FIELD] = architecture_fingerprint("# The old architecture, before an H2 revision")
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "ui stack approved for an older architecture")
    return repo


def test_changed_architecture_no_stops_before_gemini_and_creates_nothing(tmp_path, approve_h2, capsys):
    repo = make_repo_with_old_fingerprint(tmp_path)
    ask, asked = recording_ask("no")

    outcome, agent = run_patch(repo, ask)

    assert outcome is None
    assert len(asked) == 1 and QUESTION in asked[0] and "--h2b-ui-stack" in asked[0]
    assert agent.client.requests == []
    assert git(repo, "branch", "--list", "agent/*") == ""
    assert not (repo / "outputs" / "proposed_changes").exists()
    assert "No Gemini request was made and no agent branch was created." in capsys.readouterr().out


def test_changed_architecture_yes_continues(tmp_path, approve_h2):
    repo = make_repo_with_old_fingerprint(tmp_path)
    ask, asked = recording_ask("maybe", "yes")  # asks again until yes or no

    outcome, agent = run_patch(repo, ask)

    assert len(asked) == 2
    assert outcome["agent_commit"].branch == "agent/T7-frontend-attempt-1"
    assert len(agent.client.requests) == 1


def test_old_snapshot_without_fingerprint_gets_a_note_only(tmp_path, approve_h2, capsys):
    repo = make_frontend_repo(tmp_path)  # ui_stack from before I8: no fingerprint
    ask, asked = recording_ask()

    outcome, _agent = run_patch(repo, ask)

    assert asked == []
    assert outcome["agent_commit"] is not None
    output = capsys.readouterr().out
    assert output.count("no architecture fingerprint, so it is not checked") == 1
