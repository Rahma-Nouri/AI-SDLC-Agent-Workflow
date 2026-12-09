import json
import pytest

import pilot.app.backend.generation as gen
import pilot.app.backend.main as main_mod


SOURCE = (
    "Photosynthesis converts light energy into chemical energy inside chloroplasts.\n"
    "What is the primary function of mitochondria in a eukaryotic cell?\n"
    "Newton's second law states that force equals mass times acceleration.\n"
)

BLUEPRINT = {
    "topics": [
        {"name": "Biology", "share": 0.5},
        {"name": "Physics", "share": 0.5},
    ]
}


def mc(prompt="Which organelle performs oxidative phosphorylation in animal cells?",
       topic="Biology", **kw):
    d = {
        "question_type": "MULTIPLE_CHOICE",
        "prompt": prompt,
        "options": ["Nucleus", "Mitochondrion", "Ribosome", "Golgi"],
        "correct_option": "B",
        "difficulty": "basic",
        "topic": topic,
        "points": 10,
    }
    d.update(kw)
    return d


def sa(prompt, topic="Physics", **kw):
    d = {
        "question_type": "SHORT_ANSWER",
        "prompt": prompt,
        "model_answer": "Some answer",
        "difficulty": "advanced",
        "topic": topic,
    }
    d.update(kw)
    return d


def fake_llm(monkeypatch, questions, fenced=False):
    payload = json.dumps({"questions": questions})
    if fenced:
        payload = "```json\n" + payload + "\n```"
    monkeypatch.setattr(gen, "generate_text", lambda prompt: payload)


def three_good():
    return [
        mc(),
        sa("Explain how a net torque changes the angular velocity of a spinning disk."),
        mc("Identify the pigment that absorbs red and blue light in leaves?", topic="Biology",
           correct_option="Nucleus" if False else "Mitochondrion"),
    ]


# Criterion 2: exact verbatim copy of a source line is detected
def test_verbatim_exact_line_detected():
    assert gen.is_verbatim_duplicate(
        "What is the primary function of mitochondria in a eukaryotic cell?", SOURCE)


# Criterion 2: case/whitespace-altered copy still detected
def test_verbatim_case_whitespace_detected():
    assert gen.is_verbatim_duplicate(
        "  WHAT is the   primary function of MITOCHONDRIA in a eukaryotic cell?  ", SOURCE)


# Criterion 2: sentence in the middle of a line (split by period) is detected
def test_verbatim_sentence_in_line_detected():
    src = "Intro text here. The mitochondria is the powerhouse of the cell and makes ATP. More text."
    assert gen.is_verbatim_duplicate("The mitochondria is the powerhouse of the cell and makes ATP", src)


# Criterion 2: novel question is not flagged
def test_novel_not_flagged():
    assert not gen.is_verbatim_duplicate(
        "Describe how a catalyst affects activation energy in an enzyme reaction.", SOURCE)


# Criterion 2: empty inputs are not flagged and do not crash
def test_empty_inputs():
    assert not gen.is_verbatim_duplicate("", SOURCE)
    assert not gen.is_verbatim_duplicate("Some prompt about things here", "")


# Criterion 2: threshold parameter is honored
def test_threshold_respected():
    p = "What is the main function of mitochondria in a eukaryotic cell?"
    assert gen.is_verbatim_duplicate(p, SOURCE, threshold=0.5)
    assert not gen.is_verbatim_duplicate(p, SOURCE, threshold=1.01)


# Criterion 2: pipeline drops verbatim duplicates and counts them
def test_pipeline_drops_duplicates(monkeypatch):
    qs = three_good() + [
        sa("What is the primary function of mitochondria in a eukaryotic cell?", topic="Biology"),
    ]
    fake_llm(monkeypatch, qs)
    res = gen.generate_exam_questions(BLUEPRINT, SOURCE)
    assert res["dropped_duplicates"] == 1
    assert len(res["accepted_questions"]) == 3
    for q in res["accepted_questions"]:
        assert "primary function of mitochondria" not in q.prompt


# Criterion 1: valid questions accepted, markdown fences handled
def test_pipeline_accepts_fenced_json(monkeypatch):
    fake_llm(monkeypatch, three_good(), fenced=True)
    res = gen.generate_exam_questions(BLUEPRINT, SOURCE)
    assert len(res["accepted_questions"]) == 3
    assert res["dropped_duplicates"] == 0
    assert res["dropped_invalid"] == 0


# Criterion 1: letter correct_option is mapped to option text
def test_letter_correct_option_mapped(monkeypatch):
    fake_llm(monkeypatch, three_good())
    res = gen.generate_exam_questions(BLUEPRINT, SOURCE)
    assert res["accepted_questions"][0].correct_option == "Mitochondrion"


# Criterion 1: questions with off-blueprint topics are dropped as invalid
def test_off_topic_dropped(monkeypatch):
    qs = three_good() + [sa("Explain the causes of the French Revolution in detail please.", topic="History")]
    fake_llm(monkeypatch, qs)
    res = gen.generate_exam_questions(BLUEPRINT, SOURCE)
    assert res["dropped_invalid"] == 1
    assert all(q.topic in ("Biology", "Physics") for q in res["accepted_questions"])


# Criterion 1: topic matching is case-insensitive
def test_topic_case_insensitive(monkeypatch):
    qs = three_good()
    qs[0]["topic"] = "biology"
    fake_llm(monkeypatch, qs)
    res = gen.generate_exam_questions(BLUEPRINT, SOURCE)
    assert len(res["accepted_questions"]) == 3


# Criterion 1: malformed MC items (3 options, bad correct, dup options) dropped as invalid
def test_invalid_mc_dropped(monkeypatch):
    bad1 = mc(options=["a", "b", "c"])
    bad2 = mc(correct_option="Z answer")
    bad3 = mc(options=["a", "a", "b", "c"])
    fake_llm(monkeypatch, three_good() + [bad1, bad2, bad3])
    res = gen.generate_exam_questions(BLUEPRINT, SOURCE)
    assert res["dropped_invalid"] == 3
    assert len(res["accepted_questions"]) == 3


# Criterion 1: short answer without model_answer is invalid; difficulty enum enforced
def test_invalid_sa_and_difficulty(monkeypatch):
    bad1 = sa("Explain conservation of momentum in elastic collisions fully.", model_answer="  ")
    bad2 = mc(difficulty="impossible")
    fake_llm(monkeypatch, three_good() + [bad1, bad2])
    res = gen.generate_exam_questions(BLUEPRINT, SOURCE)
    assert res["dropped_invalid"] == 2


# Criterion 1: count outside 3..8 raises GenerationError
@pytest.mark.parametrize("n", [0, 2, 9])
def test_question_count_bounds(monkeypatch, n):
    qs = [mc(prompt=f"Unique question number {i} about cellular respiration pathways?") for i in range(n)]
    fake_llm(monkeypatch, qs)
    with pytest.raises(gen.GenerationError):
        gen.generate_exam_questions(BLUEPRINT, SOURCE)


# Criterion 1: non-JSON / wrong structure raises GenerationError
def test_bad_json_raises(monkeypatch):
    monkeypatch.setattr(gen, "generate_text", lambda p: "not json at all")
    with pytest.raises(gen.GenerationError):
        gen.generate_exam_questions(BLUEPRINT, SOURCE)
    monkeypatch.setattr(gen, "generate_text", lambda p: json.dumps({"items": []}))
    with pytest.raises(gen.GenerationError):
        gen.generate_exam_questions(BLUEPRINT, SOURCE)


# Criterion 1: LLM exception is wrapped in GenerationError
def test_llm_failure_wrapped(monkeypatch):
    def boom(p):
        raise RuntimeError("down")
    monkeypatch.setattr(gen, "generate_text", boom)
    with pytest.raises(gen.GenerationError):
        gen.generate_exam_questions(BLUEPRINT, SOURCE)


# Criterion 1: prompt sent to the LLM includes blueprint topics and source text
def test_prompt_contains_blueprint_and_source(monkeypatch):
    seen = {}

    def cap(p):
        seen["p"] = p
        return json.dumps({"questions": three_good()})
    monkeypatch.setattr(gen, "generate_text", cap)
    gen.generate_exam_questions(BLUEPRINT, SOURCE)
    assert "Biology" in seen["p"] and "Physics" in seen["p"]
    assert "Newton's second law" in seen["p"]


# ---------- API / progress tests ----------

def _setup_app(tmp_path):
    from fastapi.testclient import TestClient
    from pilot.app.backend.blueprints import ExamBlueprint
    from pilot.app.backend.models import Document

    db = tmp_path / "t.db"
    app = main_mod.create_app(db_url=f"sqlite:///{db.as_posix()}")
    client = TestClient(app)
    client.__enter__()
    sf = app.state.session_factory
    with sf() as s:
        user = main_mod.ensure_demo_user(s)
        s.add(Document(id="doc1", user_id=user.id, title="d", doc_type="EXAM_SAMPLE",
                       storage_path="x", parsed_text=SOURCE, status="PARSED"))
        s.commit()
        s.add(ExamBlueprint(id="bp1", document_id="doc1", user_id=user.id,
                            blueprint_json=json.dumps(BLUEPRINT)))
        s.commit()
    return client


# Criterion 3: generate endpoint returns 202 + job_id immediately and status reaches READY
def test_api_generation_ready(tmp_path, monkeypatch):
    client = _setup_app(tmp_path)
    try:
        fake_llm(monkeypatch, three_good())
        r = client.post("/api/v1/exams/generate", json={"source_blueprint_id": "bp1"})
        assert r.status_code == 202
        job = r.json()["job_id"]
        st = client.get(f"/api/v1/exams/{job}/status").json()
        assert st["status"] == "READY"
        assert st["questions_ready"] == 3
        assert st["message"]
        detail = client.get(f"/api/v1/exams/{job}")
        assert detail.status_code == 200
        body = detail.json()
        assert body["total_questions"] == 3
        assert [q["sequence_order"] for q in body["questions"]] == [1, 2, 3]
        for q in body["questions"]:
            assert "correct_option" not in q and "model_answer" not in q
    finally:
        client.__exit__(None, None, None)


# Criterion 3: status endpoint reports GENERATING while pipeline in flight, exam detail 409
def test_api_status_generating(tmp_path):
    client = _setup_app(tmp_path)
    try:
        from pilot.app.backend.models import GeneratedExam
        sf = client.app.state.session_factory
        with sf() as s:
            u = main_mod.ensure_demo_user(s)
            s.add(GeneratedExam(id="ex1", user_id=u.id, source_blueprint_id="bp1",
                                title="t", is_adaptive=False, status="GENERATING"))
            s.commit()
        main_mod.JOB_PROGRESS["ex1"] = {"status": "GENERATING", "message": "Pipeline running",
                                        "questions_ready": 0, "dropped_duplicates": 0,
                                        "dropped_invalid": 0}
        st = client.get("/api/v1/exams/ex1/status").json()
        assert st["status"] == "GENERATING"
        assert st["message"] == "Pipeline running"
        assert client.get("/api/v1/exams/ex1").status_code == 409
    finally:
        client.__exit__(None, None, None)


# Criterion 3: pipeline failure ends in FAILED, never stuck GENERATING
def test_api_generation_failure_not_stuck(tmp_path, monkeypatch):
    client = _setup_app(tmp_path)
    try:
        monkeypatch.setattr(gen, "generate_text", lambda p: "garbage")
        r = client.post("/api/v1/exams/generate", json={"source_blueprint_id": "bp1"})
        job = r.json()["job_id"]
        st = client.get(f"/api/v1/exams/{job}/status").json()
        assert st["status"] == "FAILED"
        assert st["questions_ready"] == 0
    finally:
        client.__exit__(None, None, None)


# Criterion 2+3: all-duplicate output fails and reports dropped_duplicates count
def test_api_all_duplicates_reports_count(tmp_path, monkeypatch):
    client = _setup_app(tmp_path)
    try:
        dups = [
            sa("Photosynthesis converts light energy into chemical energy inside chloroplasts.", topic="Biology"),
            sa("What is the primary function of mitochondria in a eukaryotic cell?", topic="Biology"),
            sa("Newton's second law states that force equals mass times acceleration.", topic="Physics"),
        ]
        fake_llm(monkeypatch, dups)
        r = client.post("/api/v1/exams/generate", json={"source_blueprint_id": "bp1"})
        job = r.json()["job_id"]
        st = client.get(f"/api/v1/exams/{job}/status").json()
        assert st["status"] == "FAILED"
        assert st["dropped_duplicates"] == 3
    finally:
        client.__exit__(None, None, None)


# Criterion 3: unknown blueprint returns 404, unknown exam status 404
def test_api_not_found(tmp_path):
    client = _setup_app(tmp_path)
    try:
        r = client.post("/api/v1/exams/generate", json={"source_blueprint_id": "nope"})
        assert r.status_code == 404
        assert client.get("/api/v1/exams/nope/status").status_code == 404
    finally:
        client.__exit__(None, None, None)
