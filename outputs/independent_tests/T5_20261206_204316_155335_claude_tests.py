import json
import pytest

import pilot.app.backend.analysis as analysis


def _valid_payload(**over):
    p = {
        "topics": [{"name": "Algebra", "share": 0.6}, {"name": "Geometry", "share": 0.4}],
        "question_types": ["multiple choice", "short answer"],
        "questions": [
            {"summary": "Solve x+2=5", "topic": "Algebra", "question_type": "short answer", "difficulty": "basic"},
            {"summary": "Area of circle", "topic": "Geometry", "question_type": "multiple choice", "difficulty": "intermediate"},
            {"summary": "Prove theorem", "topic": "Geometry", "question_type": "short answer", "difficulty": "advanced"},
        ],
        "format_notes": "Two sections",
    }
    p.update(over)
    return p


def _patch(monkeypatch, response):
    calls = []

    def fake(prompt, *a, **k):
        calls.append(prompt)
        if isinstance(response, Exception):
            raise response
        return response if isinstance(response, str) else json.dumps(response)

    monkeypatch.setattr(analysis, "generate_text", fake)
    return calls


def test_topic_distribution_and_taxonomy_extracted(monkeypatch):
    # criterion 1: topic distributions and question taxonomies extracted
    _patch(monkeypatch, _valid_payload())
    r = analysis.analyze_document("Q1. Solve x+2=5\nQ2. Area of circle")
    assert [t["name"] for t in r["topics"]] == ["Algebra", "Geometry"]
    assert abs(sum(t["share"] for t in r["topics"]) - 1.0) < 1e-9
    assert r["question_types"] == ["multiple choice", "short answer"]
    assert len(r["questions"]) == 3
    assert r["format_notes"] == "Two sections"


def test_prompt_contains_document_text(monkeypatch):
    # criterion 1: LLM prompt is built from the ingested document
    calls = _patch(monkeypatch, _valid_payload())
    analysis.analyze_document("UNIQUE_MARKER_XYZ question text")
    assert len(calls) == 1
    assert "UNIQUE_MARKER_XYZ" in calls[0]


def test_difficulty_tiers_classified(monkeypatch):
    # criterion 2: difficulty tiers basic/intermediate/advanced preserved
    _patch(monkeypatch, _valid_payload())
    r = analysis.analyze_document("some exam")
    assert [q["difficulty"] for q in r["questions"]] == ["basic", "intermediate", "advanced"]


def test_invalid_difficulty_rejected(monkeypatch):
    # criterion 2: unknown difficulty tier is rejected
    p = _valid_payload()
    p["questions"][0]["difficulty"] = "impossible"
    _patch(monkeypatch, p)
    with pytest.raises(analysis.AnalysisError):
        analysis.analyze_document("exam")


def test_missing_difficulty_rejected(monkeypatch):
    # criterion 2: question without difficulty is rejected
    p = _valid_payload()
    del p["questions"][1]["difficulty"]
    _patch(monkeypatch, p)
    with pytest.raises(analysis.AnalysisError):
        analysis.analyze_document("exam")


def test_result_is_json_serializable_standard_shape(monkeypatch):
    # criterion 3: standardized JSON format
    _patch(monkeypatch, _valid_payload())
    r = analysis.analyze_document("exam")
    again = json.loads(json.dumps(r))
    assert set(again) == {"topics", "question_types", "questions", "format_notes"}
    assert set(again["questions"][0]) == {"summary", "topic", "question_type", "difficulty"}
    assert set(again["topics"][0]) == {"name", "share"}


def test_markdown_fenced_response_parsed(monkeypatch):
    # criterion 3: fenced LLM output still yields standardized JSON
    _patch(monkeypatch, "Here you go:\n```json\n" + json.dumps(_valid_payload()) + "\n```")
    r = analysis.analyze_document("exam")
    assert len(r["questions"]) == 3


def test_non_json_response_raises(monkeypatch):
    # criterion 3: garbage LLM output raises AnalysisError
    _patch(monkeypatch, "I cannot do that")
    with pytest.raises(analysis.AnalysisError):
        analysis.analyze_document("exam")


def test_llm_failure_wrapped(monkeypatch):
    # criterion 1: LLM errors become AnalysisError
    _patch(monkeypatch, RuntimeError("boom"))
    with pytest.raises(analysis.AnalysisError):
        analysis.analyze_document("exam")


@pytest.mark.parametrize("text", ["", "   \n\t "])
def test_empty_text_raises_without_llm_call(monkeypatch, text):
    # criterion 1: empty documents rejected before calling the LLM
    calls = _patch(monkeypatch, _valid_payload())
    with pytest.raises(analysis.AnalysisError):
        analysis.analyze_document(text)
    assert calls == []


def test_shares_not_summing_to_one_rejected(monkeypatch):
    # criterion 1: topic distribution must sum approx 1
    _patch(monkeypatch, _valid_payload(topics=[{"name": "Algebra", "share": 0.3}, {"name": "Geometry", "share": 0.3}]))
    with pytest.raises(analysis.AnalysisError):
        analysis.analyze_document("exam")


def test_share_out_of_range_rejected(monkeypatch):
    # criterion 1: share above 1 rejected
    _patch(monkeypatch, _valid_payload(topics=[{"name": "Algebra", "share": 1.5}, {"name": "Geometry", "share": -0.5}]))
    with pytest.raises(analysis.AnalysisError):
        analysis.analyze_document("exam")


def test_question_with_undeclared_topic_rejected(monkeypatch):
    # criterion 1: question topics must be in the distribution
    p = _valid_payload()
    p["questions"][0]["topic"] = "Chemistry"
    _patch(monkeypatch, p)
    with pytest.raises(analysis.AnalysisError):
        analysis.analyze_document("exam")


def test_empty_lists_rejected(monkeypatch):
    # criterion 1: empty questions list rejected
    _patch(monkeypatch, _valid_payload(questions=[]))
    with pytest.raises(analysis.AnalysisError):
        analysis.analyze_document("exam")


def test_long_document_truncated(monkeypatch):
    # criterion 1: very long documents are truncated in the prompt
    calls = _patch(monkeypatch, _valid_payload())
    analysis.analyze_document("a" * 50000)
    assert len(calls[0]) < 30000


def test_json_array_response_rejected(monkeypatch):
    # criterion 3: wrong top-level JSON shape rejected
    _patch(monkeypatch, "[1,2,3]")
    with pytest.raises(analysis.AnalysisError):
        analysis.analyze_document("exam")


# ---- persistence via API ----

def _client(tmp_path, monkeypatch):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    import pilot.app.backend.main as main
    app = main.create_app(db_url=f"sqlite:///{(tmp_path / 't.db').as_posix()}")
    return main, TestClient(app), app


def _insert_doc(main, app, text, status="PARSED"):
    from pilot.app.backend.models import Document
    with app.state.session_factory() as s:
        u = main.ensure_demo_user(s)
        d = Document(id="doc-1", user_id=u.id, title="t", doc_type="EXAM_SAMPLE",
                     storage_path="x", parsed_text=text, status=status)
        s.add(d)
        s.commit()
    return "doc-1"


def test_blueprint_persisted_and_retrievable(tmp_path, monkeypatch):
    # criterion 3: metadata persisted as JSON and retrievable
    main, client, app = _client(tmp_path, monkeypatch)
    _patch(monkeypatch, _valid_payload())
    with client:
        did = _insert_doc(main, app, "Exam text Q1 Q2")
        r = client.post(f"/api/v1/documents/{did}/analysis")
        assert r.status_code == 201
        body = r.json()
        assert body["document_id"] == did
        assert body["blueprint"]["questions"][2]["difficulty"] == "advanced"
        g = client.get(f"/api/v1/blueprints/{body['blueprint_id']}")
        assert g.status_code == 200
        assert g.json()["blueprint"] == body["blueprint"]
        from pilot.app.backend.blueprints import ExamBlueprint
        with app.state.session_factory() as s:
            row = s.query(ExamBlueprint).filter_by(id=body["blueprint_id"]).first()
            stored = json.loads(row.blueprint_json)
        assert stored == body["blueprint"]


def test_analysis_failure_not_persisted(tmp_path, monkeypatch):
    # criterion 3: invalid LLM output yields 502 and nothing stored
    main, client, app = _client(tmp_path, monkeypatch)
    _patch(monkeypatch, "not json")
    with client:
        did = _insert_doc(main, app, "Exam text")
        r = client.post(f"/api/v1/documents/{did}/analysis")
        assert r.status_code == 502
        from pilot.app.backend.blueprints import ExamBlueprint
        with app.state.session_factory() as s:
            assert s.query(ExamBlueprint).count() == 0


def test_analysis_unknown_and_unparsed_documents(tmp_path, monkeypatch):
    # criterion 1: unknown doc 404, unparsed doc 409, unknown blueprint 404
    main, client, app = _client(tmp_path, monkeypatch)
    _patch(monkeypatch, _valid_payload())
    with client:
        assert client.post("/api/v1/documents/nope/analysis").status_code == 404
        did = _insert_doc(main, app, None, status="FAILED")
        assert client.post(f"/api/v1/documents/{did}/analysis").status_code == 409
        assert client.get("/api/v1/blueprints/nope").status_code == 404
