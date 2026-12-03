"""H2b gate: the human approves, revises, or rejects the pilot's UI stack.

The architecture approved at H2 leaves the frontend framework open, and the
Frontend Developer Agent needs one final choice. The human only decides:
- approve: the proposal is stored as "ui_stack" in the approved snapshot.
- revise:  the human's feedback goes to the Architect, which proposes again;
           or (I9) the human only changes where the package versions come from.
- reject:  nothing is stored.

I9: the Architect lists the npm packages; their versions come from npm
("npm view <package> version"), not from Gemini's training data. The human sees
the Architect's guess, npm's current version and the pilot's package.json side
by side, and the approved versions are stored as ui_stack.versions.

Every decision is saved as a record file (outputs/approvals/). This gate does
not commit it: files under outputs/ are run records, and the Pilot Git Agent
commits them on the next agent branch.
"""

import hashlib
import json
import re
import subprocess
from datetime import datetime
from pathlib import Path

from agents.agent_contracts import usage_record
from agents.frontend_environment import npm_command
from agents.h3_review import ask_choice, write_decision_record

GATE = "H2b"
RECORD_NAME = "UI-stack"  # This gate belongs to the whole project, not to one task.

# I8: which architecture the approved UI stack was based on. Stored NEXT TO
# "ui_stack" in the snapshot (UiStackProposal forbids extra fields), and in the record.
FINGERPRINT_FIELD = "ui_stack_architecture_sha256"


def architecture_fingerprint(architecture):
    """sha256 of the architecture text, computed the same way at H2b and at --frontend-patch.

    Line endings and outer whitespace do not count: the snapshot keeps the CRLF text
    read from the Windows working copy, while a merged H2 revision stores the
    Architect's LF text. Only a real change of the content changes the fingerprint.
    """
    text = architecture.replace("\r\n", "\n").replace("\r", "\n").strip()
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# I9: where the approved versions come from. "npm" is the default.
VERSION_SOURCES = ("npm", "architect", "pilot")
UNKNOWN = "unknown"          # npm could not be asked (no network, no npm)
NOT_ON_NPM = "not on npm"    # npm answered: this package does not exist
NPM_VERSION = re.compile(r"^\d+\.\d+\.\d+\S*$")


def npm_current_versions(names, runner=None, platform=None, timeout_seconds=60):
    """{name: current version | UNKNOWN | NOT_ON_NPM}, one "npm view" per package.

    Never raises: with no network every package is UNKNOWN. After the first
    failure that is not "package not found", npm is not asked again, so an
    offline run does not wait for every package.
    """
    run = runner or subprocess.run
    found, reachable = {}, True
    for name in names:
        if not reachable:
            found[name] = UNKNOWN
            continue
        try:
            done = run(
                [npm_command("npm", platform), "view", name, "version", "--fetch-retries=1"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout_seconds, shell=False, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            done = None
        lines = (done.stdout or "").split() if done is not None and done.returncode == 0 else []
        if lines and NPM_VERSION.match(lines[-1]):
            found[name] = lines[-1]
        elif done is not None and "E404" in (done.stderr or "") + (done.stdout or ""):
            found[name] = NOT_ON_NPM
        else:
            found[name], reachable = UNKNOWN, False
    return found


def pilot_package_versions(pilot_root, frontend_folder):
    """{name: (section, version)} from the pilot's current package.json; {} if there is none."""
    path = Path(pilot_root) / frontend_folder / "package.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    found = {}
    for section in ("dependencies", "devDependencies"):
        values = data.get(section) if isinstance(data, dict) else None
        for name, version in (values or {}).items() if isinstance(values, dict) else ():
            if isinstance(version, str):
                found[name] = (section, version)
    return found


def with_versions(proposal, source, current, pilot):
    """The proposal with versions from the chosen source, and where each one came from.

    npm: npm's current version; the Architect's guess only when npm gave none.
    pilot: keep every package the pilot's package.json has, with its version
    (added to the list if the Architect did not name it); the other packages as npm.
    """
    packages = [package.model_dump() for package in proposal.packages]
    versions, sources = {}, {}
    if source == "pilot":
        listed = {package["name"] for package in packages}
        for name, (section, version) in pilot.items():
            if name not in listed:
                packages.append({"name": name, "section": section, "architect_version": version})
            versions[name], sources[name] = version, "pilot"
    for package in packages:
        name = package["name"]
        if name in versions:
            continue
        npm_version = current.get(name, UNKNOWN)
        if source != "architect" and NPM_VERSION.match(npm_version):
            versions[name], sources[name] = npm_version, "npm"
        else:
            versions[name] = package["architect_version"]
            sources[name] = "architect" if source == "architect" else f"architect ({npm_version})"
    updated = proposal.model_copy(update={"versions": {}}).model_dump()
    return type(proposal).model_validate({**updated, "packages": packages, "versions": versions}), sources


def show_packages(proposal, current, pilot, sources):
    print("\nPackages (Architect's guess | current on npm | pilot's package.json now -> approved):")
    for package in proposal.packages:
        name = package.name
        pilot_version = pilot.get(name, (None, "-"))[1]
        print(
            f"  - {name} ({package.section}): {package.architect_version} | {current.get(name, UNKNOWN)}"
            f" | {pilot_version} -> {proposal.versions.get(name)}  [{sources.get(name)}]"
        )
    if UNKNOWN in current.values():
        print("  npm could not be asked for some packages (no network?): their version is the Architect's guess.")


def print_list(title, items):
    print(f"\n{title}:")
    for item in items:
        print(f"  - {item}")


def show_proposal(proposal):
    print("\n" + "=" * 70)
    print("H2b - HUMAN APPROVAL: UI STACK")
    print("=" * 70)
    for label, field in (
        ("Framework", "framework"),
        ("Language", "language"),
        ("Build tool", "build_tool"),
        ("Test runner", "test_runner"),
        ("Package manager", "package_manager"),
        ("Frontend folder", "frontend_folder"),
    ):
        print(f"{label}: {getattr(proposal, field)}")
        print(f"  Why: {getattr(proposal.reasons, field)}")
    print_list("Alternatives considered", proposal.alternatives_considered)
    print_list("Risks", proposal.risks)
    print("=" * 70)


def run_h2b_review(
    *, orchestrator, architect, specification, snapshot, pilot_root, store_ui_stack, ask=input, lookup_versions=None
):
    """Show the proposal, take the human's decision, and act on it.

    store_ui_stack(proposal): saves the approved proposal in the snapshot.
    lookup_versions(names): the current npm versions (a fake in the tests).
    Returns a dict with the final decision, or None if no proposal could be made.
    """
    lookup_versions = lookup_versions or npm_current_versions

    def propose(previous_proposal=None, feedback=None):
        """Ask the Architect. None means the run must stop (the reason is printed)."""
        try:
            return architect.propose_ui_stack(
                specification,
                snapshot["architecture"],
                snapshot["tasks"],
                previous_proposal=previous_proposal,
                feedback=feedback,
            )
        except Exception as error:
            print(f"\nThe Architect could not make a valid UI stack proposal: {error}")
            print("Nothing was stored.")
            return None

    def prepare(new_proposal):
        """npm is asked once per Architect proposal; versions start from npm (I9)."""
        if new_proposal is None or not new_proposal.packages:
            return new_proposal, new_proposal, {}, {}, {}, "npm"
        print("\nLooking up the current version of each package on npm...")
        current = lookup_versions([package.name for package in new_proposal.packages])
        pilot = pilot_package_versions(pilot_root, new_proposal.frontend_folder)
        with_npm, sources = with_versions(new_proposal, "npm", current, pilot)
        return new_proposal, with_npm, current, pilot, sources, "npm"

    # base: the Architect's own proposal; proposal: base with the chosen versions.
    base, proposal, current, pilot, sources, source = prepare(propose())

    while proposal is not None:
        show_proposal(proposal)
        if proposal.packages:
            show_packages(proposal, current, pilot, sources)
        decision = ask_choice(ask, "Enter 'approve', 'revise', or 'reject': ", ("approve", "revise", "reject"))

        feedback, new_source = "", None
        if decision == "revise" and proposal.packages:
            what = ask_choice(
                ask,
                "Revise 'versions' (choose where they come from; no Gemini request) or 'stack' (feedback to the Architect): ",
                ("versions", "stack"),
            )
            if what == "versions":
                choices = VERSION_SOURCES if pilot else VERSION_SOURCES[:2]
                new_source = ask_choice(ask, f"Take the versions from {', '.join(choices)}: ", choices)
                feedback = f"Version source: {new_source} (no Gemini request)"
        while decision == "revise" and not feedback:
            feedback = ask("Your feedback for the Architect: ").strip()

        try:
            # Store before writing the record, so a saved "approve" record can
            # never exist for a UI stack that did not reach the snapshot.
            if decision == "approve":
                store_ui_stack(proposal)

            record_path = write_decision_record(
                pilot_root,
                RECORD_NAME,
                {
                    "gate": GATE,
                    "decision": decision,
                    "decided_at": datetime.now().isoformat(timespec="seconds"),
                    "proposal": proposal.model_dump(),
                    "feedback": feedback,
                    # I9: where each version came from, and what npm answered.
                    "version_source": source if proposal.packages else None,
                    "version_sources": sources,
                    "npm_current": current,
                    # The architecture the Architect saw for this proposal (I8).
                    FINGERPRINT_FIELD: architecture_fingerprint(snapshot["architecture"]),
                    # The Architect's Gemini request for the proposal shown above
                    # (its latest request; None = not reported or a test fake).
                    # A versions-only revise made no request: None, so usage is not counted twice.
                    "llm_usage": None if new_source else usage_record(getattr(architect, "last_llm_usage", None)),
                },
                gate=GATE,
            )
        except OSError as error:
            print(f"\nCould not save this decision: {error}")
            print("Stopped. Check the snapshot and outputs/approvals/ in the pilot workspace.")
            return None

        orchestrator.record_approval(GATE, decision, feedback)
        print(f"\nDecision record: {record_path}")

        if decision == "approve":
            print("H2b approved: the UI stack is stored in the approved snapshot.")
            return {"decision": "approve", "ui_stack": proposal.model_dump()}

        if decision == "reject":
            print("H2b rejected: nothing was stored in the approved snapshot.")
            return {"decision": "reject"}

        if new_source:
            source = new_source
            proposal, sources = with_versions(base, source, current, pilot)
            continue

        print("\nThe Architect is revising the proposal...")
        base, proposal, current, pilot, sources, source = prepare(propose(previous_proposal=base, feedback=feedback))

    return None
