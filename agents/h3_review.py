"""H3 gate: the human accepts, revises, or rejects the agent's implementation.

The human only decides. The agents do the work:
- approve: the human gives a short reason (required, saved in the record).
  The Pilot Git Agent merges the agent branch into pilot/main and
  pushes it; the pilot issue gets a comment. The human also says whether all
  acceptance criteria are met: then the issue is closed (board: Done),
  otherwise it stays open (board: In Progress).
- revise:  the human's feedback goes to the Backend Agent, which changes the
  code on the same branch; the tests run again. Tests stay frozen unless the
  human explicitly allows test changes for this revision.
- reject:  the agent branch is deleted; pilot/main stays as it was.

Every decision is saved as a record file (outputs/approvals/), so the human's
decisions stay traceable in Git, not only in memory.

Docs mode (P2.3): a Documentation Agent branch has no tests. The screen shows
the document's automatic reference checks instead of test evidence, "approve"
needs no second confirmation, and "revise" sends the feedback to the
Documentation Agent, which rewrites the document on the same branch.
"""

import json
import re
from datetime import datetime
from pathlib import Path, PurePosixPath

from agents.claude_testing_agent import RECORDS_FOLDER as INDEPENDENT_TESTS_FOLDER
from agents.claude_testing_agent import IndependentTestReport
from agents.correction_loop import (
    BACKEND_TESTS, CorrectionLoopReport, agent_reports_on_branch, report_claim_findings, run_revision,
)
from agents.output_validation import validate_files
from agents.pilot_board import (
    TODO,
    approved_task_ids,
    find_issue_safely,
    find_pilot_issue,
    finish_issue_after_approval,
    set_task_status,
)
from agents.pilot_git_agent import PilotGitError, branch_role

TIMESTAMP = re.compile(r"_(\d{8}_\d{6}_\d{6})\.json$")


def h3_evidence(pilot_root, branch_files=None):
    """(evidence report, later reports skipped) for H3.

    branch_files: the report files the branch itself added. Reports of tasks
    merged earlier stay in the folder, so without this list a branch with no
    tests of its own would show another task's result as its evidence.

    I17: the evidence is the newest report with a real test run. A newer report
    that ran no test AND committed no code (for example a revision that failed
    on Gemini 503/429) is skipped and listed. A newer report that committed code
    without testing it stays the evidence: the code changed untested.
    """
    folder = Path(pilot_root) / "outputs" / "test_results"
    paths = [path for path in folder.glob("*.json") if TIMESTAMP.search(path.name)] if folder.is_dir() else []
    if branch_files is not None:
        own_names = {PurePosixPath(path).name for path in branch_files}
        paths = [path for path in paths if path.name in own_names]
    paths.sort(key=lambda path: TIMESTAMP.search(path.name).group(1))
    reports = [CorrectionLoopReport.model_validate_json(path.read_text(encoding="utf-8")) for path in paths]
    for index in range(len(reports) - 1, -1, -1):
        report = reports[index]
        if report.runs or report.regression_runs or any(fix.code_commit for fix in report.fix_attempts):
            return report, reports[index + 1:]
    return (reports[-1], []) if reports else (None, [])


def latest_test_report(pilot_root, branch_files=None):
    """The report H3 shows as evidence (see h3_evidence)."""
    return h3_evidence(pilot_root, branch_files)[0]


EXTERNAL = re.compile(r"proposal: (?:external: Gemini )?(429|500|503|504|timeout|connection)\b")


def attempt_reason(report):
    """(reason, external?) of a later attempt that ran no test."""
    error = report.llm_usage.error if report.llm_usage else None
    if error:
        return error, True
    for fix in report.fix_attempts:
        match = EXTERNAL.search(fix.detail)
        if match:
            return match.group(1), True
    return (report.fix_attempts[-1].outcome if report.fix_attempts else report.final_result), False


def later_attempts_note(later):
    """'3 later attempts failed before any test: 503, 503, 429 (external)'."""
    if not later:
        return None
    reasons = [attempt_reason(report) for report in later]
    if all(external for _reason, external in reasons):
        listed = ", ".join(reason for reason, _ in reasons) + " (external)"
    else:
        listed = ", ".join(reason + (" (external)" if external else "") for reason, external in reasons)
    count = f"{len(later)} later attempt{'s' if len(later) != 1 else ''}"
    return f"{count} failed before any test: {listed}"


def failed_regression_files(report):
    """The regression files whose run failed, with their owners."""
    failed = [run.command for run in report.regression_runs if not run.passed]
    paths = [path for path in report.regression_tests
             if any(PurePosixPath(path).name in command for command in failed)]
    return ", ".join(f"{path} ({report.regression_owners.get(path, '?')})" for path in paths or report.regression_tests)


def show_regression(report):
    """I17: the regression tests, separate from the task tests."""
    if report.regression_result is None:
        print("  Regression tests: not checked (this report is older than I17, or no test ran).")
        return
    print(f"  Regression tests (other committed test files): {report.regression_result}")
    for path in report.regression_tests:
        print(f"  - {path} ({report.regression_owners.get(path, '?')})")
    for run in report.regression_runs:
        print(f"  Regression run: exit code {run.exit_code}, passed {run.passed}")
    for note in report.regression_not_run:
        print(f"  ! {note}")
    failed = [run for run in report.regression_runs if not run.passed]
    if failed:
        print("  End of the failed regression output:")
        print("  " + failed[-1].output_tail[-1200:].replace("\n", "\n  "))


def revision_history(git_agent, pilot_root, task_id):
    """I15: the H3 revise records this branch added, oldest first (each keeps its own feedback)."""
    history = []
    try:
        paths = git_agent.files_added_on_branch("outputs/approvals/")
    except PilotGitError:
        return history
    for path in sorted(paths, key=lambda item: PurePosixPath(item).name):
        if not PurePosixPath(path).name.startswith(f"{task_id}_H3_revise_"):
            continue
        try:
            data = json.loads((Path(pilot_root) / path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}  # an unreadable record is still listed by name
        if not isinstance(data, dict):
            data = {}
        history.append({
            "record": PurePosixPath(path).name,
            "decided_at": data.get("decided_at"),
            "feedback": data.get("notes"),
            "tests_may_change": data.get("tests_may_change"),
        })
    return history


def write_decision_record(pilot_root, task_id, payload, gate="H3"):
    folder = Path(pilot_root) / "outputs" / "approvals"
    folder.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    path = folder / f"{task_id}_{gate}_{payload['decision']}_{timestamp}.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8", newline="\n")
    return path


def comment_on_pilot_issue(github, task_id, text):
    """Best effort: a GitHub problem must not undo the human's decision."""
    if github is None:
        print("GitHub not available: no issue comment was written.")
        return None
    try:
        number = find_pilot_issue(github, task_id)
        if number is None:
            print(f"No pilot issue found for {task_id}: no comment was written.")
            return None
        github.comment_on_issue(number, text)
        print(f"Commented on pilot issue #{number}.")
        return number
    except Exception as error:
        print(f"Could not comment on the pilot issue: {error}")
        return None


def update_board_after_reject(github, git_agent, task_id):
    """Back to Todo, unless an earlier attempt of this task was already approved (merged)."""
    if github is None:
        return
    try:
        already_approved = task_id in approved_task_ids(git_agent)
    except Exception as error:
        print(f"WARNING: could not check the earlier H3 approvals; the board was not updated: {error}")
        return
    if already_approved:
        print(f"Board: {task_id} was approved at H3 before, so its Status stays as it is.")
    else:
        set_task_status(github, task_id, TODO)


def ask_reason(ask, prompt):
    """Ask until the human types a non-empty answer (spaces only count as empty)."""
    while True:
        answer = ask(prompt).strip()
        if answer:
            return answer
        print("A reason is required. Please enter a short reason.")


def ask_choice(ask, prompt, choices):
    while True:
        answer = ask(prompt).strip().lower()
        if answer in choices:
            return answer
        print(f"Please enter one of: {', '.join(choices)}")


def print_report_list(title, items):
    if not items:
        print(f"  {title}: none reported")
        return
    print(f"  {title}:")
    for item in items:
        print(f"  - {item}")


def show_agent_reports(reports):
    """What the agent itself said: open problems, assumptions, criteria status."""
    print("\nAgent's own report (its claims, not test evidence):")
    print("  From: " + (", ".join(report["file_name"] for report in reports) or "no report found on this branch"))

    # Problems can be mentioned in any report, so collect them all (without
    # repeats). Criteria status changes over time, so only the newest one counts.
    for title, field in (("Unresolved issues", "unresolved_issues"), ("Assumptions", "assumptions")):
        print_report_list(title, list(dict.fromkeys(item for report in reports for item in report.get(field) or [])))

    criteria = (reports[-1].get("acceptance_criteria") or []) if reports else []
    print_report_list(
        "Acceptance criteria (newest report)",
        [f"[{item.get('status', 'none reported')}] {item.get('criterion', 'none reported')}" for item in criteria],
    )


def newest_independent_report(git_agent, pilot_root):
    """W2: the newest Claude Testing Agent report this branch added, or None."""
    try:
        paths = [path for path in git_agent.files_added_on_branch(INDEPENDENT_TESTS_FOLDER + "/")
                 if path.endswith("_report.json")]
    except PilotGitError:
        return None
    # <task>_<timestamp>_report.json: the timestamp makes the newest sort last.
    for path in sorted(paths, key=lambda item: PurePosixPath(item).name, reverse=True):
        try:
            return IndependentTestReport.model_validate_json((Path(pilot_root) / path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return None


def show_independent_tests(independent):
    """W2: a separate section, evidence only; the decision logic does not use it."""
    print("\nIndependent tests (Claude Testing Agent - not written by the code agent):")
    if independent is None:
        print("  none yet (run: python main.py --claude-tests)")
        return
    print(f"  {independent.status}: {independent.passed} passed, {independent.failed} failed, "
          f"{independent.errors} errors ({independent.test_file})")
    if independent.detail:
        print(f"  ! {independent.detail}")
    for item in independent.failing_tests:
        print(f"  - {item.name}: {item.error}")
    if independent.failing_tests:
        print("  These tests may be wrong too: read them before using a failure in revise feedback.")


def show_review(task, summary, report, agent_reports=(), later=(), independent=None):
    print("\n" + "=" * 70)
    print("H3 - HUMAN REVIEW: IMPLEMENTATION AND TEST EVIDENCE")
    print("=" * 70)
    print(f"Task:   {task['task_id']} - {task.get('title', '')}")
    print(f"Branch: {summary['branch']}")
    print("\nAgent commits:")
    for line in summary["commits"]:
        print(f"  {line}")
    print("\nChanged files (without run records):")
    print(summary["changed_files"] or "  none")
    print("\nLatest test evidence:")
    if report is None:
        print("  No test report found on this branch.")
    else:
        print(f"  {report.trigger}: {report.final_result} -> {report.decision}")
        note = later_attempts_note(list(later))
        if note:
            print(f"  ! {note}")
        print(f"  Task tests ({task['task_id']}): {', '.join(report.tests_run) or 'none'}")
        for run in report.runs:
            print(f"  Run {run.attempt}: exit code {run.exit_code}, passed {run.passed}")
        if report.validation:
            print("  Automatic checks (warnings - they can be wrong, you decide):")
            for finding in report.validation:
                print(f"  ! {finding.file}:{finding.line} - {finding.message}")
        else:
            print("  Automatic checks: no warnings.")
        if report.runs and not report.runs[-1].passed:
            print("  End of the last test output:")
            print("  " + report.runs[-1].output_tail[-1200:].replace("\n", "\n  "))
        show_regression(report)
    show_independent_tests(independent)
    show_agent_reports(list(agent_reports))
    print("=" * 70)


DOCS_PREFIX = "pilot/docs/"


def document_checks(git_agent, pilot_root):
    """The automatic reference checks on the documents the branch added or changed,
    plus R1 and R3 on the Documentation Agent's newest report (I6: T1 docs case)."""
    documents = git_agent.files_added_on_branch(DOCS_PREFIX)
    return documents, validate_files(pilot_root, documents) + report_claim_findings(git_agent, pilot_root)


def show_document_review(task, summary, documents, findings, agent_reports=()):
    print("\n" + "=" * 70)
    print("H3 - HUMAN REVIEW: DOCUMENT")
    print("=" * 70)
    print(f"Task:   {task['task_id']} - {task.get('title', '')}")
    print(f"Branch: {summary['branch']}")
    print("\nAgent commits:")
    for line in summary["commits"]:
        print(f"  {line}")
    print("\nChanged files (without run records):")
    print(summary["changed_files"] or "  none")
    print("\nPlease READ the document before you decide (a document has no tests):")
    for path in documents or ["  no document found on this branch"]:
        print(f"  {path}")
    if findings:
        print("\nAutomatic checks (warnings - they can be wrong, you decide):")
        for finding in findings:
            print(f"  ! {finding.file}:{finding.line} - {finding.message}")
    else:
        print("\nAutomatic checks: no warnings (every path and code name in backticks exists).")
    show_agent_reports(list(agent_reports))
    print("=" * 70)


def run_document_revision(*, orchestrator, task, architecture, pilot_root, branch, feedback,
                          docs_agent, git_agent, build_project_context, save_proposal):
    """One revision of a document after an H3 "revise": the agent rewrites it on the same branch.

    Returns a small dict for the screen and the caller: outcome, detail, findings.
    """

    task_id = task["task_id"]
    work_package = orchestrator.delegate_task(
        task, architecture=architecture, project_context=build_project_context(pilot_root)
    )
    work_package["instructions"] = (
        f"{work_package['instructions']}\n\n"
        "REVISION REQUEST\n"
        f"Your document is committed on branch {branch}. The human reviewer asked for changes:\n"
        f"{feedback}\n"
        "Return the complete updated document. Keep everything the feedback does not ask to change."
    )

    try:
        revision = docs_agent.create_patch(work_package)
    except Exception as error:
        return {"outcome": "failed", "detail": f"No revision proposal: {error}", "findings": []}

    patch_path, report_path = save_proposal(revision, "revise1_")
    declared = [item.path for item in revision.changed_files]
    try:
        commit = git_agent.commit_fix_on_current_branch(
            task_id, patch_path, declared, revision.summary, kind="H3 revision",
            record_paths=[patch_path, report_path], frozen_prefixes=(),
            reason="Proposed by the Documentation Agent after the human's H3 feedback. "
                   "Not approved yet: waiting for the H3 decision.",
        )
    except PilotGitError as error:
        git_agent.commit_records(task_id, [patch_path, report_path], "Record a revision proposal that could not be applied")
        return {"outcome": "failed", "detail": str(error), "findings": []}

    _documents, findings = document_checks(git_agent, pilot_root)
    return {"outcome": "committed", "detail": revision.summary, "code_commit": commit.code_commit, "findings": findings}


def run_h3_review(
    *,
    orchestrator,
    task,
    architecture,
    pilot_root,
    git_agent,
    environment,
    backend_agent_factory,
    github,
    build_project_context,
    save_proposal,
    ask=input,
    revision_options=None,
):
    """Show the evidence, take the human's decision, and let the agents act on it.

    revision_options: extra settings for a revision (frontend: run_tests, frozen).
    """

    revision_options = revision_options or {}
    frozen = revision_options.get("frozen", BACKEND_TESTS)
    task_id = task["task_id"]
    summary = git_agent.branch_summary()
    branch = summary["branch"]
    role = branch_role(branch)
    is_document = role == "docs"
    agent_reports = agent_reports_on_branch(git_agent, pilot_root, task_id, role)

    if is_document:
        report = None
        documents, findings = document_checks(git_agent, pilot_root)
        show_document_review(task, summary, documents, findings, agent_reports)
    else:
        report, later = h3_evidence(pilot_root, git_agent.files_added_on_branch("outputs/test_results/"))
        show_review(task, summary, report, agent_reports, later, newest_independent_report(git_agent, pilot_root))

    decision = ask_choice(ask, "Enter 'approve', 'revise', or 'reject': ", ("approve", "revise", "reject"))
    tests_passed = report is not None and report.final_result == "passed"
    regression_failed = report is not None and report.regression_result == "failed"

    # A document has no tests, so "no test report" is not a reason to ask twice.
    if decision == "approve" and not is_document and (not tests_passed or regression_failed):
        if not tests_passed:
            print("\nThe latest tests did NOT pass.")
        if regression_failed:
            # I17: a failing regression test asks twice, like failing task tests.
            print(f"\nThe regression tests did NOT pass: {failed_regression_files(report)}.")
        confirm = ask_choice(ask, "Type 'approve' again to approve anyway, or 'cancel': ", ("approve", "cancel"))
        if confirm == "cancel":
            print("H3 cancelled. The branch keeps waiting.")
            return {"decision": "cancelled", "branch": branch}

    record = {
        "gate": "H3",
        "task_id": task_id,
        "branch": branch,
        "decision": decision,
        "decided_at": datetime.now().isoformat(timespec="seconds"),
        "latest_tests": report.final_result if report else None,
        "regression_tests": report.regression_result if report else None,  # I17
        "agent_commits": summary["commits"],
    }
    if is_document:
        record["latest_tests"] = "not_applicable (document)"
        record["documents"] = documents
        record["document_checks"] = [f"{item.file}:{item.line} - {item.message}" for item in findings]

    if decision == "approve":
        # Checked first, before any record is written: a hand-made change outside
        # outputs/ must stop the approval (the human never edits the pilot).
        git_agent.refuse_changes_outside_records()

        # A short reason is required, so every approval in the evaluation is explained.
        record["reason"] = ask_reason(ask, "Short reason for approving (saved in the record): ")

        # Asked now, so the answer is part of the approve record; the agent acts
        # on it only after a successful merge (an unmerged task is never closed).
        # A docs approval merges only a document, not the task's code, so it must
        # not close the issue or move the card (I4, #80): no question, no board call.
        issue_number = None if is_document else find_issue_safely(github, task_id)
        close_issue = None
        if is_document:
            print("Docs approval: the pilot issue is not closed and the board is not changed (code is not done).")
        elif issue_number is not None:
            close_issue = ask_choice(
                ask, f"Are all acceptance criteria of issue #{issue_number} met? Close it? (yes/no): ", ("yes", "no")
            ) == "yes"
        record["issue"] = issue_number
        record["issue_closed"] = close_issue
        # I15: every revision of this branch, so the approval shows what was revised before.
        record["revisions"] = revision_history(git_agent, pilot_root, task_id)

        orchestrator.record_approval("H3", "approve", record["reason"])
        record_path = write_decision_record(pilot_root, task_id, record)
        # Records left over from earlier steps (for example an H2 approve record)
        # are committed with it as run records, so they do not block the merge.
        leftovers = [Path(pilot_root) / path for path in git_agent.pending_records()]
        git_agent.commit_records(task_id, [record_path, *leftovers], "Record the H3 approval")
        merge_commit = git_agent.merge_into_base(task_id, branch)
        print(f"\nMerged {branch} into pilot/main: {merge_commit}")
        pushed = True
        try:
            git_agent.push_base()
            print("Pushed pilot/main to GitHub.")
        except Exception as error:
            pushed = False
            print(f"Push failed (the merge is kept locally): {error}")
        approval_comment = (
            f"H3 approved by the human reviewer. The Pilot Git Agent merged `{branch}` into "
            f"`pilot/main` (merge commit `{merge_commit}`). Latest tests: {record['latest_tests']}."
        )
        if close_issue:
            # I15: one comment only; the closing comment carries the approval text.
            finish_issue_after_approval(github, task_id, issue_number, True, approval_comment)
        else:
            comment_on_pilot_issue(github, task_id, approval_comment)
            if not is_document:
                finish_issue_after_approval(github, task_id, issue_number, close_issue)
        return {"decision": "approve", "branch": branch, "merge_commit": merge_commit, "pushed": pushed}

    if decision == "reject":
        record["notes"] = ask("Why do you reject it? (saved in the record): ").strip()
        orchestrator.record_approval("H3", "reject", record["notes"])
        # The branch's committed records (reports, test results) are copied to
        # pilot/main before it is deleted; the record lists them.
        record["copied_records"] = git_agent.delete_agent_branch(branch)
        # Written after the deletion, so the record lands on pilot/main as a run
        # record; the next agent branch commits it, so the decision is not lost.
        write_decision_record(pilot_root, task_id, record)
        print(f"\nDeleted {branch}. pilot/main is unchanged.")
        comment_on_pilot_issue(
            github, task_id,
            f"H3 rejected by the human reviewer: `{branch}` was deleted. Reason: {record['notes'] or 'not given'}.",
        )
        update_board_after_reject(github, git_agent, task_id)
        return {"decision": "reject", "branch": branch}

    # revise
    feedback = ""
    while not feedback:
        feedback = ask(f"Your feedback for the {'Documentation' if is_document else role.title()} Agent: ").strip()

    if is_document:
        # No tests to freeze or re-run: the agent rewrites the document, then the
        # human reviews it again with a new --h3-review.
        record["notes"] = feedback
        orchestrator.record_approval("H3", "revise", feedback)
        record_path = write_decision_record(pilot_root, task_id, record)
        git_agent.commit_records(task_id, [record_path], "Record the H3 revision request")
        print(f"\nREVISION on {branch}")
        revision = run_document_revision(
            orchestrator=orchestrator, task=task, architecture=architecture, pilot_root=Path(pilot_root),
            branch=branch, feedback=feedback, docs_agent=backend_agent_factory(), git_agent=git_agent,
            build_project_context=build_project_context, save_proposal=save_proposal,
        )
        print(f"Revision: {revision['outcome']} - {revision['detail']}")
        for finding in revision["findings"]:
            print(f"  ! {finding.file}:{finding.line} - {finding.message}")
        print("Review the document again with: python main.py --h3-review")
        return {"decision": "revise", "branch": branch, "document_revision": revision}

    tests_may_change = ask_choice(
        ask, "May the agent change test files for this revision? (yes/no): ", ("yes", "no")
    ) == "yes"
    record.update({"notes": feedback, "tests_may_change": tests_may_change})
    orchestrator.record_approval("H3", "revise", feedback)
    record_path = write_decision_record(pilot_root, task_id, record)
    git_agent.commit_records(task_id, [record_path], "Record the H3 revision request")

    print(f"\nREVISION on {branch}")
    revision_report = run_revision(
        orchestrator=orchestrator,
        task=task,
        architecture=architecture,
        pilot_root=Path(pilot_root),
        branch=branch,
        feedback=feedback,
        tests_may_change=tests_may_change,
        tests_generated=report.tests_run if report else frozen.on_branch(git_agent),
        last_run=report.runs[-1] if report and report.runs else None,
        backend_agent=backend_agent_factory(),
        git_agent=git_agent,
        build_project_context=build_project_context,
        save_proposal=save_proposal,
        prepare_environment=environment.prepare,
        **revision_options,
    )
    return {"decision": "revise", "branch": branch, "revision_report": revision_report}
