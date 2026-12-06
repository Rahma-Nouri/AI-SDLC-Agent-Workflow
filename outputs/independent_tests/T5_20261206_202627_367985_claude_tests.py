import json
import pytest

import pilot.app.backend.analysis as analysis
import pilot.app.backend.main as main
from pilot.app.backend.analysis import AnalysisError, analyze_document


SAMPLE = {
    "topics": [
        {"name": "Algebra", "share": 0.6},
        {"name": "Geometry", "share": 0.4},
    ],
    "question_types": ["multiple choice", "short answer"],
    "questions": [
        {"summary": "Solve x+2=5", "topic": "Algebra",
         "question_type": "short answer", "difficulty": "basic"},
        {"summary": "Area of triangle", "topic": "Geometry",
         "question_type": "multiple choice", "difficulty": "intermediate"},
        {"summary": "Prove the theorem", "topic": "Geometry",
         "question_type": "short answer", "difficulty": "advanced"},
    ],
    "format_notes": "Two sections, 10 questions each.",
}


@pytest.fixture
def llm(monkeypatch):
    state = {"prompts": [], "response": json.dumps(SAMPLE)}

    def fake(prompt, *a, **k):
        state["prompts"].append(prompt)
        r = state["response"]
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(analysis, "generate_text", fake)
    return state


def test_topic_distribution_and_taxonomy_extracted(llm):
    # Criterion 1: pipeline extracts topic distributions and question taxonomies
    result = analyze_document("Q1. Solve x+2=5\nQ2. Area of triangle")
    assert [t["name"] for t in result["topics"]] == ["Algebra", "Geometry"]
    assert abs(sum(t["share"] for t in result["topics"]) - 1.0) < 1e-6
    assert result["question_types"] == ["multiple choice", "short answer"]
    assert len(result["questions"]) == 3
    assert result["questions"][1]["topic"] == "Geometry"
    assert result["questions"][1]["question_type"] == "multiple choice"
    assert result["format_notes"] == SAMPLE["format_notes"]


def test_document_text_is_sent_to_llm(llm):
    # Criterion 1: LLM prompt is built from the ingested exam text
    analyze_document("UNIQUE_MARKER_Q7 compute the integral")
    assert len(llm["prompts"]) == 1
    assert "UNIQUE_MARKER_Q7" in llm["prompts"][0]


def test_markdown_fenced_response_is_handled(llm):
    # Criterion 1: realistic LLM output wrapped in ```json fences is parsed
    llm["response"] = "Here you go:\n```json\n" + json.dumps(SAMPLE) + "\n```\n"
    result = analyze_document("some exam")
    assert len(result["questions"]) == 3


def test_difficulty_tiers_classified(llm):
    # Criterion 2: each question has a difficulty tier among basic/intermediate/advanced
    result = analyze_document("exam")
    tiers = [q["difficulty"] for q in result["questions"]]
    assert tiers == ["basic", "intermediate", "advanced"]


def test_invalid_difficulty_rejected(llm):
    # Criterion 2: tiers outside the allowed set are rejected
    bad = json.loads(json.dumps(SAMPLE))
    bad["questions"][0]["difficulty"] = "impossible"
    llm["response"] = json.dumps(bad)
    with pytest.raises(AnalysisError):
        analyze_document("exam")


def test_missing_difficulty_rejected(llm):
    # Criterion 2: a question without a difficulty is not accepted
    bad = json.loads(json.dumps(SAMPLE))
    del bad["questions"][0]["difficulty"]
    llm["response"] = json.dumps(bad)
    with pytest.raises(AnalysisError):
        analyze_document("exam")


def test_share_out_of_range_rejected(llm):
    # Criterion 3: standardized schema rejects topic share > 1
    bad = json.loads(json.dumps(SAMPLE))
    bad["topics"][0]["share"] = 1.7
    llm["response"] = json.dumps(bad)
    with pytest.raises(AnalysisError):
        analyze_document("exam")


def test_non_json_response_raises_analysis_error(llm):
    # Criterion 3: malformed LLM output raises AnalysisError
    llm["response"] = "I cannot do that, sorry."
    with pytest.raises(AnalysisError):
        analyze_document("exam")


def test_llm_failure_wrapped(llm):
    # Criterion 3: LLM connection failure surfaces as AnalysisError
    llm["response"] = RuntimeError("network down")
    with pytest.raises(AnalysisError):
        analyze_document("exam")


@pytest.mark.parametrize("txt", ["", "   \n\t "])
def test_empty_text_rejected_without_llm_call(llm, txt):
    # Criterion 1: empty documents are rejected before calling LLM
    with pytest.raises(AnalysisError):
        analyze_document(txt)
    assert llm["prompts"] == []


def test_result_is_json_serializable_standard_keys(llm):
    # Criterion 3: output is standardized JSON with fixed keys
    result = analyze_document("exam")
    dumped = json.loads(json.dumps(result))
    assert set(dumped.keys()) == {"topics", "question_types", "questions", "format_notes"}
    for q in dumped["questions"]:
        assert set(q.keys()) == {"summary", "topic", "question_type", "difficulty"}


# ---------- persistence via API ----------

def _client_and_doc(tmp_path, monkeypatch, parsed_text="Q1 Solve x", status="PARSED"):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from pilot.app.backend.models import Document

    monkeypatch.setattr(main, "get_storage_dir", lambda: tmp_path)
    app = main.create_app(db_url="sqlite:///" + str(tmp_path / "t.db").replace("\\", "/"))
    client = TestClient(app)
    client.__enter__()
    with app.state.session_factory() as s:
        user = main.ensure_demo_user(s)
        doc = Document(id="doc-1", user_id=user.id, title="Exam",
                       doc_type="EXAM_SAMPLE", storage_path=str(tmp_path / "x"),
                       parsed_text=parsed_text, status=status)
        s.add(doc)
        s.commit()
    return app, client


def test_blueprint_persisted_and_retrievable(tmp_path, monkeypatch, llm):
    # Criterion 3: metadata persisted as standardized JSON and retrievable
    app, client = _client_and_doc(tmp_path, monkeypatch)
    try:
        r = client.post("/api/v1/documents/doc-1/analysis")
        assert r.status_code == 201
        body = r.json()
        assert body["document_id"] == "doc-1"
        assert body["blueprint"]["questions"][2]["difficulty"] == "advanced"

        from pilot.app.backend.blueprints import ExamBlueprint
        with app.state.session_factory() as s:
            rec = s.query(ExamBlueprint).filter_by(id=body["blueprint_id"]).first()
            assert rec is not None
            stored = json.loads(rec.blueprint_json)
        assert stored == body["blueprint"]
        assert stored["topics"][0]["name"] == "Algebra"

        g = client.get(f"/api/v1/blueprints/{body['blueprint_id']}")
        assert g.status_code == 200
        assert g.json()["blueprint"] == stored
    finally:
        client.__exit__(None, None, None)


def test_failed_analysis_persists_nothing(tmp_path, monkeypatch, llm):
    # Criterion 3: invalid LLM output yields 502 and no stored blueprint
    app, client = _client_and_doc(tmp_path, monkeypatch)
    try:
        llm["response"] = "not json"
        r = client.post("/api/v1/documents/doc-1/analysis")
        assert r.status_code == 502
        from pilot.app.backend.blueprints import ExamBlueprint
        with app.state.session_factory() as s:
            assert s.query(ExamBlueprint).count() == 0
    finally:
        client.__exit__(None, None, None)


def test_unparsed_document_not_analyzed(tmp_path, monkeypatch, llm):
    # Criterion 1: only successfully ingested documents are analyzed
    app, client = _client_and_doc(tmp_path, monkeypatch, parsed_text=None, status="FAILED")
    try:
        r = client.post("/api/v1/documents/doc-1/analysis")
        assert r.status_code == 409
        assert llm["prompts"] == []
        assert client.post("/api/v1/documents/nope/analysis").status_code == 404
        assert client.get("/api/v1/blueprints/nope").status_code == 404
    finally:
        client.__exit__(None, None, None)
