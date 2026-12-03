"""I6 (#82): warnings for probably overstated "addressed" criteria (R1-R3) and for
assertions removed by a fix or revision (R4). Small versions of the real pilot
cases; temporary folders only."""

import json
import shutil

import pytest

from agents.correction_loop import removed_assertion_findings, validate_branch
from agents.output_validation import check_removed_assertions, check_report_claims, known_test_names
from agents.pilot_git_agent import PilotGitAgent
from test_pilot_git_agent import git, make_pilot_repo

REPORT = "outputs/proposed_changes/T2_backend_20261203_132553_754951_report.json"
TEST_FILE = "tests/test_backend_parser.py"


def criterion(text, evidence, status="addressed"):
    return {"criterion": text, "status": status, "evidence": evidence}


def checks(findings):
    return [(item.check, item.line) for item in findings]


def write_test_file(root, text):
    path = root / TEST_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --- R1: strong claim (T2 attempt-2: real test names, but strong words) -------

def test_r1_strong_words_are_a_hint_even_with_real_test_names():
    report = {"acceptance_criteria": [
        criterion("Extraction libraries are benchmarked against multi-column PDFs.",
                  "Verified in test_benchmark_extraction_measures_throughput."),
        criterion("Parsing pipeline extracts text content without structural corruption.",
                  "Verified in test_multi_column_pdf_extraction_extracts_both_columns."),
        criterion("Error handling routines catch corrupted documents gracefully.",
                  "Verified in test_corrupted_pdf_data_raises_gracefully."),
    ]}
    known = {"test_benchmark_extraction_measures_throughput", "test_multi_column_pdf_extraction_extracts_both_columns",
             "test_corrupted_pdf_data_raises_gracefully"}

    findings = check_report_claims(REPORT, report, "backend", known)

    assert checks(findings) == [("criteria_strong_claim", 1), ("criteria_strong_claim", 2)]
    assert "strong claim 'benchmarked' - check that a test really proves it" in findings[0].message
    assert "strong claim 'without' - check that a test really proves it" in findings[1].message
    assert findings[0].file == REPORT


# --- R2: no existing test named (T2 attempt-1) --------------------------------

def test_r2_evidence_that_names_only_a_file_or_class_is_flagged_for_code_agents(tmp_path):
    write_test_file(tmp_path, "class TestDocumentParser:\n    def test_benchmark_extraction(self):\n        assert True\n")
    report = {"acceptance_criteria": [
        criterion("Error handling routines catch corrupted documents gracefully.",
                  "Handled via CorruptedDocumentError, verified in tests/test_backend_parser.py."),
        criterion("Error handling for empty documents.", "Verified by TestDocumentParser."),
    ]}
    known = known_test_names(tmp_path)

    assert known == {"test_benchmark_extraction"}
    findings = check_report_claims(REPORT, report, "backend", known)
    assert checks(findings) == [("criteria_no_test", 1), ("criteria_no_test", 2)]
    assert "the evidence names no existing test" in findings[0].message
    # The Documentation Agent writes no tests, so R2 does not apply to it.
    assert check_report_claims(REPORT, report, "docs", known) == []


# --- R3: the agent takes its own claim back (T1 docs, T2 attempt-1) ------------

def test_r3_hedge_words_in_evidence_or_assumptions_are_flagged():
    report = {
        "acceptance_criteria": [
            criterion("Architecture Decision Records are documented.",
                      "ADR-001 to ADR-004 with Status 'Proposed - waiting for human approval at H3'."),
        ],
        "assumptions": ["The environment may run with lightweight native stream parsing fallback."],
    }

    findings = check_report_claims("outputs/proposed_changes/T1_docs_report.json", report, "docs", set())

    assert checks(findings) == [("criteria_hedge", 1), ("criteria_hedge", 1), ("criteria_hedge", 1)]
    assert "the evidence says 'proposed'" in findings[0].message
    assert "the evidence says 'waiting'" in findings[1].message
    assert findings[2].message.startswith("assumption 1 says 'fallback'")


# --- R4: assertions removed by a revision (2c35be0 on agent/T2-attempt-2) -------

OLD_TEST = '''def draw():
    return ["Section A: Algorithms", "Question 1: Quicksort"]


def test_both_columns():
    text = parse(draw())
    assert "Section A: Algorithms" in text
    assert "Question 1: Quicksort" in text
    assert "Option A: LRU Policy" in text


def test_benchmark():
    assert result["chars_per_sec"] > 0
'''
NEW_TEST = '''def draw():
    return ["Section A: Algorithms", "Question 1: Quicksort"]


def test_reading_order():
    text = parse(draw())
    position = text.find("Question 1: Quicksort")
    assert position != -1
    assert result["layout"] == "multi_column"
    assert result["char_count"] > 0
    assert result["page_count"] > 0
'''


def commit_test_change(tmp_path, old, new):
    repo, _snapshot = make_pilot_repo(tmp_path)
    write_test_file(repo, old)
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "agent: first patch")
    write_test_file(repo, new)
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "agent: H3 revision")
    return repo, git(repo, "rev-parse", "--short", "HEAD")


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_r4_values_no_longer_checked_are_flagged_even_when_the_count_grows(tmp_path):
    repo, commit = commit_test_change(tmp_path, OLD_TEST, NEW_TEST)

    findings = removed_assertion_findings(PilotGitAgent(repo), [commit])

    assert checks(findings) == [("removed_assertions", 0)]
    message = findings[0].message
    # 4 removed, 4 added: a count alone would see nothing wrong.
    assert f"commit {commit}: 4 assert lines removed, 4 added" in message
    # Still drawn by the helper, but no test checks it any more.
    assert "'Section A: Algorithms'" in message and "'Option A: LRU Policy'" in message
    assert "'chars_per_sec'" in message
    # Still checked (through find() inside a test), so not listed.
    assert "Question 1" not in message
    assert findings[0].file == TEST_FILE


# --- an honest report and an honest rewrite: no warning -------------------------

def test_honest_report_and_rewrite_give_no_warning():
    report = {
        "acceptance_criteria": [
            criterion("Corrupted documents raise CorruptedDocumentError.",
                      "Proved by test_corrupted_pdf_data_raises_gracefully."),
            criterion("Text is extracted from two columns.", "Pypdf cannot separate the columns yet.",
                      status="not_addressed"),
        ],
        "assumptions": ["Documents are digital PDF exports."],
    }

    assert check_report_claims(REPORT, report, "backend", {"test_corrupted_pdf_data_raises_gracefully"}) == []
    # Assertions rewritten, but every checked value is still checked.
    old = 'def test_a():\n    assert "Section A" in text\n'
    new = 'def test_a():\n    assert text.count("Section A") == 1\n'
    assert check_removed_assertions(TEST_FILE, old, new, "abc1234") == []


# --- wiring: the warnings reach the loop report's validation list ----------------

@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_validate_branch_adds_the_report_warnings_of_the_waiting_branch(tmp_path):
    repo, _snapshot = make_pilot_repo(tmp_path)
    git(repo, "switch", "-q", "-c", "agent/T2-attempt-2")
    report_path = repo / REPORT
    report_path.parent.mkdir(parents=True)
    report_path.write_text(json.dumps({"task_id": "T2", "acceptance_criteria": [
        criterion("Extraction libraries are benchmarked.", "Benchmarked in tests/test_backend_parser.py."),
    ]}), encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "agent: records")

    findings = validate_branch(PilotGitAgent(repo), repo)

    assert checks(findings) == [("criteria_strong_claim", 1), ("criteria_no_test", 1)]
    assert all(item.file == REPORT for item in findings)
