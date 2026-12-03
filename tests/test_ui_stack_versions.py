"""I9 (#85): package versions of the UI stack come from npm and are approved at H2b.

Temporary folders, fake Gemini and fake npm only (conftest.py refuses the real "npm view").
"""

import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

import main as workflow_main
from agents.agent_contracts import UiStackProposal
from agents.frontend_developer import FrontendDeveloperAgent
from agents.h2b_ui_stack import NOT_ON_NPM, UNKNOWN, npm_current_versions
from agents.output_validation import check_package_versions, validate_files
from test_frontend_agent import approve_h2, make_frontend_repo, run_patch  # noqa: F401 (approve_h2 is a fixture)
from test_h2b_ui_stack import (
    ARCHITECT_PACKAGES, FakeArchitect, make_pilot, proposal_data, read_records, read_snapshot, real_architect,
)
from test_correction_loop import make_orchestrator

FOLDER = "pilot/app/frontend"
NPM_NOW = {"react": "19.3.1", "vite": "8.4.1", "vitest": "5.1.2"}
# The pilot's package.json today (as T7 wrote it); jsdom is not on the Architect's list.
T7_PACKAGE_JSON = {
    "dependencies": {"react": "^18.2.0"},
    "devDependencies": {"vite": "^5.1.4", "vitest": "^1.3.1", "jsdom": "^24.0.0"},
}


def with_packages(**changes):
    return proposal_data(packages=ARCHITECT_PACKAGES, **changes)


class FakeLookup:
    """Stands in for "npm view": remembers what was asked."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, names):
        self.calls.append(list(names))
        return {name: self.answers.get(name, UNKNOWN) for name in names}


def run_gate(pilot, architect, answers, lookup):
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return answers.pop(0)

    outcome = workflow_main.run_h2b_ui_stack_command(
        pilot, make_orchestrator(), architect=architect, ask=ask, lookup_versions=lookup
    )
    return outcome, asked


def write_pilot_package_json(pilot):
    folder = pilot / FOLDER
    folder.mkdir(parents=True)
    (folder / "package.json").write_text(json.dumps(T7_PACKAGE_JSON, indent=2), encoding="utf-8")


# --- npm view -------------------------------------------------------------------

def fake_npm(results):
    """A subprocess.run stand-in: one result per call, in order."""
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    return run, calls


def done(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_npm_view_reads_versions_and_not_found_packages():
    run, calls = fake_npm([done(stdout="19.3.1\n"), done(1, stderr="npm error code E404\nnpm error 404 Not Found")])

    found = npm_current_versions(["react", "made-up-pkg"], runner=run, platform="win32")

    assert found == {"react": "19.3.1", "made-up-pkg": NOT_ON_NPM}
    command, options = calls[0]
    assert command[:4] == ["npm.cmd", "view", "react", "version"] and options["shell"] is False


@pytest.mark.parametrize("failure", [
    done(1, stderr="npm error code ENOTFOUND\nnpm error network request failed"),
    OSError("npm is not installed"),
    subprocess.TimeoutExpired("npm", 60),
])
def test_no_network_gives_unknown_and_stops_asking_npm(failure):
    run, calls = fake_npm([failure])

    found = npm_current_versions(["react", "vite", "vitest"], runner=run, platform="linux")

    assert found == {"react": UNKNOWN, "vite": UNKNOWN, "vitest": UNKNOWN}
    assert len(calls) == 1  # an offline run does not wait for every package


# --- the Architect --------------------------------------------------------------

def test_architect_schema_requires_packages_and_has_no_versions():
    architect = real_architect(json.dumps(with_packages(versions={"react": "1.0.0"})))

    proposal = architect.propose_ui_stack("# Spec", "# Architecture", [])

    schema = architect.client.requests[0]["config"].response_json_schema
    assert "versions" not in schema["properties"] and "packages" in schema["required"]
    assert [package.name for package in proposal.packages] == ["react", "vite", "vitest"]
    assert proposal.versions == {}  # versions are never the Architect's
    assert "npm package" in architect.client.requests[0]["contents"]


def test_architect_without_packages_stops_cleanly(tmp_path, capsys):
    pilot = make_pilot(tmp_path)
    lookup = FakeLookup(NPM_NOW)

    outcome, _ = run_gate(pilot, real_architect(json.dumps(proposal_data())), [], lookup)

    assert outcome is None and lookup.calls == []
    assert "lists no npm packages" in capsys.readouterr().out
    assert "ui_stack" not in read_snapshot(pilot)


@pytest.mark.parametrize("name", ["react; calc", "../react", "React App"])
def test_contract_refuses_names_that_are_not_npm_packages(name):
    package = {"name": name, "section": "dependencies", "architect_version": "1.0.0"}
    with pytest.raises(ValueError):
        UiStackProposal(**proposal_data(packages=[package]))


def test_contract_refuses_versions_for_unlisted_packages():
    with pytest.raises(ValueError):
        UiStackProposal(**with_packages(versions={"left-pad": "1.0.0"}))


# --- H2b ------------------------------------------------------------------------

def test_approve_stores_npm_versions_and_shows_guess_next_to_current(tmp_path, capsys):
    pilot = make_pilot(tmp_path)
    lookup = FakeLookup(NPM_NOW)

    outcome, _ = run_gate(pilot, FakeArchitect(with_packages()), ["approve"], lookup)

    assert outcome["decision"] == "approve"
    assert read_snapshot(pilot)["ui_stack"]["versions"] == NPM_NOW
    assert "  - vitest (devDependencies): ^1.3.1 | 5.1.2 | - -> 5.1.2  [npm]" in capsys.readouterr().out
    record = read_records(pilot)[0]
    assert record["version_source"] == "npm" and record["npm_current"] == NPM_NOW
    assert record["proposal"]["versions"] == NPM_NOW
    assert lookup.calls == [["react", "vite", "vitest"]]


def test_no_network_never_blocks_and_uses_the_architect_guess(tmp_path, capsys):
    pilot = make_pilot(tmp_path)

    outcome, _ = run_gate(pilot, FakeArchitect(with_packages()), ["approve"], FakeLookup({}))

    assert outcome["decision"] == "approve"
    assert read_snapshot(pilot)["ui_stack"]["versions"] == {"react": "^18.2.0", "vite": "^5.1.4", "vitest": "^1.3.1"}
    assert read_records(pilot)[0]["version_sources"]["react"] == "architect (unknown)"
    assert "no network?" in capsys.readouterr().out


def test_revise_versions_keeps_the_pilot_versions_without_a_gemini_request(tmp_path):
    pilot = make_pilot(tmp_path)
    write_pilot_package_json(pilot)
    architect, lookup = FakeArchitect(with_packages()), FakeLookup(NPM_NOW)

    outcome, asked = run_gate(pilot, architect, ["revise", "versions", "pilot", "approve"], lookup)

    assert outcome["decision"] == "approve"
    assert len(architect.calls) == 1 and len(lookup.calls) == 1  # no new proposal, npm asked once
    ui_stack = read_snapshot(pilot)["ui_stack"]
    assert ui_stack["versions"] == {"react": "^18.2.0", "vite": "^5.1.4", "vitest": "^1.3.1", "jsdom": "^24.0.0"}
    assert {"name": "jsdom", "section": "devDependencies", "architect_version": "^24.0.0"} in ui_stack["packages"]
    revise, approve = sorted(read_records(pilot), key=lambda record: record["decision"], reverse=True)
    assert revise["decision"] == "revise" and revise["feedback"] == "Version source: pilot (no Gemini request)"
    assert revise["llm_usage"] is None
    assert approve["version_source"] == "pilot" and approve["version_sources"]["jsdom"] == "pilot"
    assert "pilot" in asked[2]


def test_pilot_is_not_offered_without_a_package_json(tmp_path, capsys):
    pilot = make_pilot(tmp_path)

    run_gate(pilot, FakeArchitect(with_packages()), ["revise", "versions", "pilot", "architect", "approve"], FakeLookup(NPM_NOW))

    assert "Please enter one of: npm, architect" in capsys.readouterr().out
    assert read_snapshot(pilot)["ui_stack"]["versions"] == {"react": "^18.2.0", "vite": "^5.1.4", "vitest": "^1.3.1"}


def test_revise_stack_asks_the_architect_and_npm_again(tmp_path):
    pilot = make_pilot(tmp_path)
    architect = FakeArchitect(with_packages(), with_packages(framework="Preact"))
    lookup = FakeLookup(NPM_NOW)

    run_gate(pilot, architect, ["revise", "stack", "Use Preact", "approve"], lookup)

    assert architect.calls[1]["feedback"] == "Use Preact"
    assert architect.calls[1]["previous_proposal"].versions == {}  # the Architect sees its own proposal
    assert len(lookup.calls) == 2
    assert read_snapshot(pilot)["ui_stack"]["framework"] == "Preact"


# --- Frontend Agent and the check ---------------------------------------------------

def approved_stack(**changes):
    return UiStackProposal(**with_packages(versions=NPM_NOW, **changes))


def test_frontend_prompt_names_the_exact_versions():
    prompt = FrontendDeveloperAgent._build_prompt({}, "", approved_stack(), {}, [], "")

    assert '  - devDependencies: "vitest": "5.1.2"' in prompt
    assert "Do not add, remove or change any of them" in prompt
    assert "Pin only versions you are sure exist" not in prompt


def test_frontend_prompt_keeps_the_old_rule_for_a_stack_without_versions():
    prompt = FrontendDeveloperAgent._build_prompt({}, "", UiStackProposal(**proposal_data()), {}, [], "")

    assert "Pin only versions you are sure exist" in prompt


def test_check_warns_on_other_versions_and_unlisted_packages():
    text = json.dumps(T7_PACKAGE_JSON, indent=2)

    findings = check_package_versions(f"{FOLDER}/package.json", text, NPM_NOW)

    messages = [finding.message for finding in findings]
    assert messages == [
        "react is '^18.2.0', but H2b approved '19.3.1'",
        "vite is '^5.1.4', but H2b approved '8.4.1'",
        "vitest is '^1.3.1', but H2b approved '5.1.2'",
        "jsdom (devDependencies) is not in the package list approved at H2b",
    ]
    assert all(finding.check == "package_versions" and finding.line > 0 for finding in findings)


def test_check_is_silent_when_package_json_matches():
    text = json.dumps({"dependencies": {"react": "19.3.1"}, "devDependencies": {"vite": "8.4.1", "vitest": "5.1.2"}})

    assert check_package_versions(f"{FOLDER}/package.json", text, NPM_NOW) == []


@pytest.mark.parametrize("versions, expected", [(NPM_NOW, 4), ({}, 0)])
def test_validate_files_uses_the_snapshot_versions(tmp_path, versions, expected):
    pilot = make_pilot(tmp_path, ui_stack=with_packages(versions=versions))
    write_pilot_package_json(pilot)

    findings = validate_files(pilot, [f"{FOLDER}/package.json"])

    assert len([finding for finding in findings if finding.check == "package_versions"]) == expected


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_frontend_patch_notes_a_stack_from_before_i9_once(tmp_path, approve_h2, capsys):
    repo = make_frontend_repo(tmp_path)  # ui_stack without versions

    outcome, _agent = run_patch(repo)

    assert outcome["agent_commit"] is not None
    assert capsys.readouterr().out.count("approved before I9 and has no approved package versions") == 1
