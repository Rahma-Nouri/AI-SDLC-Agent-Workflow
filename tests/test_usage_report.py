"""I21 (M7): --usage-report. Synthetic records in tmp_path only: no real pilot
record is copied into this repository (World 1 and World 2 stay apart)."""

import json

import pytest

import main as workflow_main
from agents.usage_report import CLAUDE, GEMINI, collect_usages, deduplicate, summarise, usage_report


def usage(requests=1, prompt=1000, output=500, total=None, attempts=1, seconds=10.0, error=None):
    return {
        "requests": requests, "prompt_tokens": prompt, "output_tokens": output,
        "total_tokens": total if total is not None else (None if None in (prompt, output) else prompt + output),
        "attempts": attempts, "duration_seconds": seconds, "waited_seconds": None, "error": error,
    }


def write(root, relative, data):
    path = root / "outputs" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def proposal(root, task, timestamp, used, role="backend", label=""):
    write(root, f"proposed_changes/{task}_{role}_{label}{timestamp}_report.json", {"task_id": task, "llm_usage": used})


def loop_record(root, task, timestamp, used, trigger="h3_revise"):
    write(root, f"test_results/{task}_{trigger}_{timestamp}.json",
          {"task_id": task, "trigger": trigger, "llm_usage": used})


def report(root):
    collected = collect_usages(root)
    deduplicated = deduplicate(collected.rows)
    return collected, deduplicated, summarise(deduplicated.kept)


def test_revise_proposal_and_its_test_result_count_once(tmp_path):
    proposal(tmp_path, "T2", "20261203_133738_000001", usage(output=5473), label="revise1_")
    loop_record(tmp_path, "T2", "20261203_133740_000001", usage(output=5473))

    _, deduplicated, totals = report(tmp_path)

    assert totals[("T2", GEMINI)].calls == 1
    assert totals[("T2", GEMINI)].output_tokens == 5473
    assert [pair[0] for pair in deduplicated.skipped] == [
        "proposed_changes/T2_backend_revise1_20261203_133738_000001_report.json"]


def test_first_patch_counts_and_loop_without_fix_is_no_call(tmp_path):
    proposal(tmp_path, "T4", "20261205_184549_000001", usage(output=4880))
    loop_record(tmp_path, "T4", "20261205_184659_000001", usage(requests=0, prompt=0, output=0, attempts=None,
                                                                 seconds=None), trigger="correction_loop")

    _, deduplicated, totals = report(tmp_path)

    assert totals[("T4", GEMINI)].calls == 1
    assert totals[("T4", GEMINI)].output_tokens == 4880
    assert deduplicated.skipped == [] and deduplicated.no_proposal == []


def test_docs_revise_counts_because_it_writes_no_test_result(tmp_path):
    proposal(tmp_path, "T1", "20261107_100000_000001", usage(output=900), role="docs")
    proposal(tmp_path, "T1", "20261107_110000_000001", usage(output=700), role="docs", label="revise1_")

    _, deduplicated, totals = report(tmp_path)

    assert totals[("T1", GEMINI)].calls == 2
    assert deduplicated.skipped == [] and deduplicated.unmatched == []


def test_two_fix_proposals_held_by_one_loop_count_once(tmp_path):
    proposal(tmp_path, "T3", "20261205_175020_000001", usage(output=5000))
    proposal(tmp_path, "T3", "20261205_175100_000001", usage(output=300), label="fix1_")
    proposal(tmp_path, "T3", "20261205_175200_000001", usage(output=200), label="fix2_")
    loop_record(tmp_path, "T3", "20261205_175300_000001", usage(requests=2, output=500, attempts=2),
                trigger="correction_loop")

    _, deduplicated, totals = report(tmp_path)

    assert len(deduplicated.skipped) == 2
    # The first patch + the loop record (one call row, two requests inside).
    assert totals[("T3", GEMINI)].calls == 2
    assert totals[("T3", GEMINI)].attempts == 3
    assert totals[("T3", GEMINI)].output_tokens == 5500


def test_unmatched_revise_proposal_counts_and_is_listed(tmp_path):
    # No test result after it (e.g. the run stopped before the re-test).
    proposal(tmp_path, "T5", "20261206_203931_000001", usage(output=6258), label="revise1_")

    collected, deduplicated, totals = report(tmp_path)
    text = usage_report(tmp_path)

    assert totals[("T5", GEMINI)].calls == 1
    assert deduplicated.unmatched == ["proposed_changes/T5_backend_revise1_20261206_203931_000001_report.json"]
    assert "Unmatched proposals (1)" in text
    assert "T5_backend_revise1_20261206_203931_000001_report.json" in text


def test_failed_calls_counted_in_errors_and_attempts(tmp_path):
    loop_record(tmp_path, "T3", "20261205_182800_000001",
                usage(requests=2, prompt=None, output=None, attempts=2, error="503"))
    loop_record(tmp_path, "T6", "20261206_223518_000001",
                usage(requests=3, prompt=None, output=None, attempts=3, error="503, 429"))

    _, deduplicated, totals = report(tmp_path)

    assert totals[("T3", GEMINI)].errors == {"503": 1}
    assert totals[("T3", GEMINI)].attempts == 2
    assert totals[("T6", GEMINI)].errors == {"503": 1, "429": 1}
    # A failed call is not "an answer without a proposal".
    assert deduplicated.no_proposal == []


def test_unreported_value_is_marked_and_known_values_are_summed(tmp_path):
    proposal(tmp_path, "T2", "20261203_132553_000001", usage(output=4742, attempts=None, seconds=None))
    loop_record(tmp_path, "T2", "20261205_182800_000001",
                usage(requests=2, prompt=None, output=None, attempts=2, error="503"))

    _, _, totals = report(tmp_path)
    text = usage_report(tmp_path)

    t2 = totals[("T2", GEMINI)]
    assert t2.output_tokens == 4742 and t2.attempts == 2
    assert {"attempts", "output_tokens", "prompt_tokens", "seconds"} <= t2.unreported
    assert "4,742*" in text


def test_records_without_usage_and_broken_json_are_reported_not_counted(tmp_path):
    write(tmp_path, "proposed_changes/T1_backend_20261102_100000_000001_report.json", {"task_id": "T1"})
    write(tmp_path, "proposed_changes/T1_backend_20261102_100000_000001_patch.json", {"files": []})  # not a report
    write(tmp_path, "test_results/T1_retest_20261102_100000_000001.json", {"task_id": "T1", "trigger": "retest"})
    write(tmp_path, "test_results/T9_h3_revise_20261210_100000_000001.json", "{ not json")
    write(tmp_path, "approvals/T1_H3_approve_20261102_100000_000001.json", {"gate": "H3", "decision": "approve"})

    collected, _, totals = report(tmp_path)
    text = usage_report(tmp_path)

    assert totals == {}
    assert collected.without_usage == {"proposed_changes": 1, "test_results": 1}  # approvals never count
    assert len(collected.warnings) == 1 and "T9_h3_revise" in collected.warnings[0]
    assert "Warnings (1)" in text
    assert "proposed_changes 1, test_results 1" in text


def test_task_and_provider_from_file_names_and_claude_cost_not_billed(tmp_path):
    write(tmp_path, "approvals/UI-stack_H2b_approve_20261205_164903_000001.json",
          {"gate": "H2b", "decision": "approve", "llm_usage": usage(output=838)})
    write(tmp_path, "approvals/UI-stack_H2b_revise_20261205_164846_000001.json",
          {"gate": "H2b", "decision": "revise", "llm_usage": None})  # versions-only revise: no request
    write(tmp_path, "approvals/architecture_H2_revise_20261205_120000_000001.json",
          {"gate": "H2", "decision": "revise", "llm_usage": usage(output=3000)})
    write(tmp_path, "independent_tests/T5_20261206_202627_000001_report.json",
          {"task_id": "T5", "usage": usage(output=3742), "cost_usd_list_equivalent": 0.25})
    write(tmp_path, "independent_tests/T5_20261206_204316_000001_report.json",
          {"task_id": "T5", "usage": usage(output=3985), "cost_usd_list_equivalent": 0.5})

    collected, _, totals = report(tmp_path)
    text = usage_report(tmp_path)

    assert set(totals) == {("UI-stack", GEMINI), ("architecture", GEMINI), ("T5", CLAUDE)}
    assert totals[("T5", CLAUDE)].calls == 2 and totals[("T5", CLAUDE)].cost_usd == pytest.approx(0.75)
    assert collected.without_usage == {}
    assert "list-price equivalent $0.75, not billed" in text


def test_answer_without_proposal_is_flagged(tmp_path):
    # The T6 MAX_TOKENS case: the call answered (tokens, no error), but no proposal was saved.
    loop_record(tmp_path, "T6", "20261206_220044_000001", usage(output=16370))

    _, deduplicated, totals = report(tmp_path)

    assert totals[("T6", GEMINI)].calls == 1
    assert deduplicated.no_proposal == ["test_results/T6_h3_revise_20261206_220044_000001.json"]
    assert "possible MAX_TOKENS" in usage_report(tmp_path)


def test_t6_like_history_gives_four_calls_and_one_429(tmp_path):
    """Same structure as the real T6 records, synthetic values."""
    proposal(tmp_path, "T6", "20261206_214942_000001", usage(requests=2, output=12710, attempts=2))
    loop_record(tmp_path, "T6", "20261206_215006_000001",
                usage(requests=0, prompt=0, output=0, attempts=None, seconds=None), trigger="correction_loop")
    loop_record(tmp_path, "T6", "20261206_223518_000001",
                usage(requests=2, prompt=None, output=None, attempts=2, error="429"))
    proposal(tmp_path, "T6", "20261209_235127_000001", usage(output=17219), label="revise1_")
    loop_record(tmp_path, "T6", "20261209_235214_000001", usage(output=17219))
    proposal(tmp_path, "T6", "20261209_235829_000001", usage(output=8366), label="revise1_")
    loop_record(tmp_path, "T6", "20261209_235849_000001", usage(output=8366))

    _, deduplicated, totals = report(tmp_path)

    t6 = totals[("T6", GEMINI)]
    assert t6.calls == 4
    assert t6.errors == {"429": 1}
    assert t6.output_tokens == 12710 + 17219 + 8366
    assert len(deduplicated.skipped) == 2 and deduplicated.unmatched == [] and deduplicated.no_proposal == []


def test_main_usage_report_asks_nothing_calls_no_llm_and_writes_nothing(tmp_path, monkeypatch, capsys):
    pilot = tmp_path / "pilot-workspace"
    proposal(pilot, "T4", "20261205_184549_000001", usage(output=4880))
    write(pilot, "test_results/T9_h3_revise_20261210_100000_000001.json", "{ broken")
    before = {path: path.read_bytes() for path in pilot.rglob("*") if path.is_file()}

    def forbidden(*args, **kwargs):
        raise AssertionError("--usage-report must not create the Orchestrator or ask anything")

    monkeypatch.setenv("PILOT_WORKSPACE", str(pilot))
    monkeypatch.setattr(workflow_main, "OrchestratorAgent", forbidden)
    monkeypatch.setattr("builtins.input", forbidden)

    workflow_main.main(["--usage-report"])  # no pilot/pilot_specification.md needed either

    output = capsys.readouterr().out
    assert "LLM usage per task and provider" in output
    assert "4,880" in output and "Warnings (1)" in output
    after = {path: path.read_bytes() for path in pilot.rglob("*") if path.is_file()}
    assert after == before
