import json
from types import SimpleNamespace

import pytest

import pilot.app.backend.grading as grading


def Q(qid, qtype="MULTIPLE_CHOICE", correct=None, model=None, points=5, prompt="P?"):
    return SimpleNamespace(
        question_id=qid,
        question_type=qtype,
        correct_option=correct,
        model_answer=model,
        points=points,
        prompt=prompt,
    )


def fake_llm_factory(calls, payload_fn):
    def fake(prompt, *a, **k):
        calls.append(prompt)
        return payload_fn(prompt)
    return fake


# Criterion 1: objective answers graded deterministically (exact match gives full points)
def test_objective_correct_full_points():
    r = grading.evaluate_objective_answer("B", "B", 7)
    assert r["score"] == 7 and r["is_correct"] is True


# Criterion 1: wrong objective answer gets 0
def test_objective_wrong_zero():
    r = grading.evaluate_objective_answer("A", "B", 7)
    assert r["score"] == 0 and r["is_correct"] is False
    assert "B" in r["feedback"]


# Criterion 1: whitespace/case-insensitive matching of options
def test_objective_normalization():
    assert grading.evaluate_objective_answer("  b \n", "B", 3)["score"] == 3
    assert grading.evaluate_objective_answer("Paris", "paris", 3)["score"] == 3


# Criterion 1: blank/None answers never score, even when correct option is blank/None
def test_objective_blank_never_scores():
    assert grading.evaluate_objective_answer("", "", 4)["score"] == 0
    assert grading.evaluate_objective_answer(None, None, 4)["score"] == 0
    assert grading.evaluate_objective_answer(None, "A", 4)["score"] == 0
    assert grading.evaluate_objective_answer("   ", "A", 4)["score"] == 0


# Criterion 1: partial-string matches must not count as correct
def test_objective_no_partial_match():
    assert grading.evaluate_objective_answer("AB", "A", 4)["score"] == 0
    assert grading.evaluate_objective_answer("A", "AB", 4)["score"] == 0


# Criterion 1: repeated grading is deterministic and uses no LLM for objective-only exams
def test_report_objective_only_no_llm_and_deterministic(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("LLM must not be called")
    monkeypatch.setattr(grading, "generate_text", boom)
    qs = [Q("q1", correct="A", points=2), Q("q2", correct="B", points=3), Q("q3", correct="C", points=5)]
    ans = {"q1": "a", "q2": "X", "q3": " C "}
    first = grading.build_evaluation_report(qs, ans)
    for _ in range(20):
        assert grading.build_evaluation_report(qs, ans) == first
    assert first["total_score"] == 7
    assert first["max_score"] == 10
    by = {e["question_id"]: e for e in first["evaluations"]}
    assert by["q1"]["correct"] is True and by["q2"]["correct"] is False
    assert by["q2"]["correct_option"] == "B"


# Criterion 1: missing answer in map for MC scores zero without crashing
def test_report_missing_mc_answer(monkeypatch):
    monkeypatch.setattr(grading, "generate_text", lambda *a, **k: "{}")
    r = grading.build_evaluation_report([Q("q1", correct="A", points=4)], {})
    assert r["total_score"] == 0 and r["max_score"] == 4


# Criterion 2: subjective answers get AI feedback and model-answer comparison
def test_subjective_feedback_and_comparison(monkeypatch):
    calls = []
    def payload(p):
        return json.dumps({"evaluations": [{
            "question_id": "s1", "score": 6,
            "feedback": "Good start. Add detail.",
            "comparison_to_model_answer": "Covers half of the model answer."}]})
    monkeypatch.setattr(grading, "generate_text", fake_llm_factory(calls, payload))
    r = grading.build_evaluation_report(
        [Q("s1", "SHORT_ANSWER", model="Photosynthesis converts light.", points=10)],
        {"s1": "Plants use light"})
    e = r["evaluations"][0]
    assert e["score"] == 6 and r["total_score"] == 6 and r["max_score"] == 10
    assert e["feedback"] == "Good start. Add detail."
    assert e["comparison_to_model_answer"] == "Covers half of the model answer."
    assert e["ai_feedback_unavailable"] is False
    assert "Photosynthesis converts light." in calls[0]
    assert "Plants use light" in calls[0]


# Criterion 2: multiple subjective questions are graded in a single LLM call, with fenced JSON
def test_subjective_single_batch_call_fenced(monkeypatch):
    calls = []
    def payload(p):
        evs = [{"question_id": i, "score": 1, "feedback": "f" + i, "comparison_to_model_answer": "c" + i}
               for i in ("a", "b", "c")]
        return "```json\n" + json.dumps({"evaluations": evs}) + "\n```"
    monkeypatch.setattr(grading, "generate_text", fake_llm_factory(calls, payload))
    qs = [Q(i, "SHORT_ANSWER", model="m" + i, points=2) for i in ("a", "b", "c")]
    r = grading.build_evaluation_report(qs, {"a": "x", "b": "y", "c": "z"})
    assert len(calls) == 1
    by = {e["question_id"]: e for e in r["evaluations"]}
    assert by["b"]["feedback"] == "fb" and by["c"]["comparison_to_model_answer"] == "cc"
    assert r["total_score"] == 3


# Criterion 2: out-of-range AI score is rejected (not awarded)
def test_subjective_score_over_max_rejected(monkeypatch):
    payload = lambda p: json.dumps({"evaluations": [{
        "question_id": "s1", "score": 99, "feedback": "f", "comparison_to_model_answer": "c"}]})
    monkeypatch.setattr(grading, "generate_text", fake_llm_factory([], payload))
    r = grading.build_evaluation_report([Q("s1", "SHORT_ANSWER", model="m", points=5)], {"s1": "ans"})
    assert r["total_score"] <= 5
    assert r["total_score"] == 0
    assert r["evaluations"][0]["ai_feedback_unavailable"] is True


# Criterion 2: LLM failure keeps objective scores and flags subjective feedback unavailable
def test_llm_failure_fallback_preserves_objective(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(grading, "generate_text", boom)
    qs = [Q("m1", correct="A", points=3), Q("s1", "SHORT_ANSWER", model="MODEL", points=4)]
    r = grading.build_evaluation_report(qs, {"m1": "A", "s1": "something"})
    by = {e["question_id"]: e for e in r["evaluations"]}
    assert by["m1"]["score"] == 3
    assert by["s1"]["score"] == 0 and by["s1"]["ai_feedback_unavailable"] is True
    assert "MODEL" in by["s1"]["comparison_to_model_answer"]
    assert r["total_score"] == 3 and r["max_score"] == 7


# Criterion 2: invalid JSON or missing question evaluations fall back safely
def test_invalid_json_and_missing_ids_fallback(monkeypatch):
    monkeypatch.setattr(grading, "generate_text", lambda *a, **k: "not json at all")
    r = grading.build_evaluation_report([Q("s1", "SHORT_ANSWER", model="m")], {"s1": "x"})
    assert r["evaluations"][0]["ai_feedback_unavailable"] is True
    payload = lambda p: json.dumps({"evaluations": [{
        "question_id": "s1", "score": 1, "feedback": "f", "comparison_to_model_answer": "c"}]})
    monkeypatch.setattr(grading, "generate_text", fake_llm_factory([], payload))
    r = grading.build_evaluation_report(
        [Q("s1", "SHORT_ANSWER", model="m"), Q("s2", "SHORT_ANSWER", model="m2")],
        {"s1": "x", "s2": "y"})
    assert all(e["ai_feedback_unavailable"] for e in r["evaluations"])
    assert r["total_score"] == 0


# Criterion 2: blank subjective answers score 0 without calling the LLM and still show model answer
def test_empty_subjective_no_llm(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no call expected")
    monkeypatch.setattr(grading, "generate_text", boom)
    r = grading.build_evaluation_report([Q("s1", "SHORT_ANSWER", model="THE MODEL")], {"s1": "   "})
    e = r["evaluations"][0]
    assert e["score"] == 0
    assert "THE MODEL" in e["comparison_to_model_answer"]
    assert e["feedback"]


# Criterion 3: comprehensive report has totals and an entry for every question with required fields
def test_report_comprehensive_structure(monkeypatch):
    payload = lambda p: json.dumps({"evaluations": [{
        "question_id": "s1", "score": 2, "feedback": "f", "comparison_to_model_answer": "c"}]})
    monkeypatch.setattr(grading, "generate_text", fake_llm_factory([], payload))
    qs = [Q("m1", correct="A", points=1), Q("s1", "SHORT_ANSWER", model="m", points=2), Q("m2", correct="B", points=1)]
    r = grading.build_evaluation_report(qs, {"m1": "A", "m2": "C", "s1": "ok"})
    assert set(r) >= {"total_score", "max_score", "evaluations"}
    assert r["max_score"] == 4 and r["total_score"] == 3
    assert sorted(e["question_id"] for e in r["evaluations"]) == ["m1", "m2", "s1"]
    for e in r["evaluations"]:
        assert set(e) >= {"question_id", "question_type", "score", "max_points", "feedback"}
        assert e["feedback"]
        assert 0 <= e["score"] <= e["max_points"]
    assert sum(e["score"] for e in r["evaluations"]) == r["total_score"]


# Criterion 3: questions with no points default to 10 and the report is JSON serializable
def test_default_points_and_serializable(monkeypatch):
    monkeypatch.setattr(grading, "generate_text", lambda *a, **k: "{}")
    r = grading.build_evaluation_report([Q("m1", correct="A", points=None)], {"m1": "A"})
    assert r["max_score"] == 10 and r["total_score"] == 10
    json.dumps(r)


# Criterion 3: submitting an exam via the API yields a full evaluation report
def test_api_submit_returns_report(tmp_path, monkeypatch):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    import pilot.app.backend.main as main
    from pilot.app.backend.exams import ExamQuestion
    from pilot.app.backend.models import GeneratedExam

    payload = lambda p: json.dumps({"evaluations": [{
        "question_id": "sq", "score": 3, "feedback": "Nice.", "comparison_to_model_answer": "Close."}]})
    monkeypatch.setattr(grading, "generate_text", fake_llm_factory([], payload))
    app = main.create_app(db_url=f"sqlite:///{(tmp_path / 't.db').as_posix()}")
    with TestClient(app) as client:
        sf = app.state.session_factory
        with sf() as s:
            user = main.ensure_demo_user(s)
            s.add(GeneratedExam(id="ex1", user_id=user.id, source_blueprint_id="bp",
                                title="T", is_adaptive=False, status="READY"))
            s.add(ExamQuestion(question_id="mq", exam_id="ex1", sequence_order=1,
                               question_type="MULTIPLE_CHOICE", prompt="p",
                               options_json=json.dumps(["A", "B"]), points=2,
                               correct_option="A", model_answer=None, topic="t", difficulty="easy"))
            s.add(ExamQuestion(question_id="sq", exam_id="ex1", sequence_order=2,
                               question_type="SHORT_ANSWER", prompt="p2", options_json=None,
                               points=4, correct_option=None, model_answer="M", topic="t",
                               difficulty="easy"))
            s.commit()
        sid = client.post("/api/v1/exams/ex1/sessions").json()["session_id"]
        r = client.put(f"/api/v1/sessions/{sid}/answers", json={"answers": [
            {"question_id": "mq", "student_answer": "A"},
            {"question_id": "sq", "student_answer": "my answer"}]})
        assert r.status_code == 200
        job = client.post(f"/api/v1/sessions/{sid}/submit").json()["job_id"]
        res = client.get(f"/api/v1/evaluations/{job}").json()
        assert res["status"] == "DONE"
        rep = res["report"]
        assert rep["session_id"] == sid
        assert rep["total_score"] == 5 and rep["max_score"] == 6
        by = {e["question_id"]: e for e in rep["evaluations"]}
        assert by["mq"]["correct"] is True
        assert by["sq"]["feedback"] == "Nice."
        assert by["sq"]["comparison_to_model_answer"] == "Close."
        # resubmission rejected
        assert client.post(f"/api/v1/sessions/{sid}/submit").status_code == 409
        assert client.get("/api/v1/evaluations/nope").status_code == 404
