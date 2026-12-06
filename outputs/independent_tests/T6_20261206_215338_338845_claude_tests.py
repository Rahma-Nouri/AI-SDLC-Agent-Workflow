import json
import pytest

import pilot.app.backend.generation as gen
import pilot.app.backend.main as main


def _mc(prompt, topic="Thermodynamics", difficulty="intermediate"):
    return {
        "question_type": "MULTIPLE_CHOICE",
        "prompt": prompt,
        "options": ["A1", "B2", "C3", "D4"],
        "correct_option": "B2",
        "model_answer": None,
        "difficulty": difficulty,
        "topic": topic,
        "points": 10,
    }


def _sa(prompt, topic="Kinematics", difficulty="basic"):
    return {
        "question_type": "SHORT_ANSWER",
        "prompt": prompt,
        "options": None,
        "correct_option": None,
        "model_answer": "Some answer",
        "difficulty": difficulty,
        "topic": topic,
        "points": 10,
    }


def _five(prompts=None):
    prompts = prompts or [
        "Explain why entropy of an isolated system never decreases over time.",
        "Which quantity remains constant during an adiabatic reversible process?",
        "Describe how a projectile's horizontal velocity behaves without drag.",
        "Which law relates net force on a body to its acceleration and mass?",
        "Summarise the role of the second law in heat engine efficiency limits.",
    ]
    return {
        "questions": [
            _mc(prompts[0]),
            _mc(prompts[1]),
            _sa(prompts[2]),
            _sa(prompts[3]),
            _mc(prompts[4]),
        ]
    }


BLUEPRINT = {
    "topics": [
        {"name": "Thermodynamics", "share": 0.6},
        {"name": "Kinematics", "share": 0.4},
    ],
    "question_types": ["MULTIPLE_CHOICE", "SHORT_ANSWER"],
}

SOURCE = (
    "Thermodynamics notes.\n"
    "Calculate the final temperature of a gas compressed adiabatically from 300 K.\n"
    "Question: What is the efficiency of a Carnot engine operating between two reservoirs?\n"
    "Kinematics is the study of motion without forces."
)


def _patch_llm(monkeypatch, response, captured=None):
    def fake(prompt, *a, **k):
        if captured is not None:
            captured.append(prompt)
        if isinstance(response, Exception):
            raise response
        return response if isinstance(response, str) else json.dumps(response)

    monkeypatch.setattr(gen, "generate_text", fake)


# Criterion 1: pipeline generates questions mirroring topic/blueprint
def test_generates_five_accepted_questions(monkeypatch):
    _patch_llm(monkeypatch, _five())
    res = gen.generate_exam_questions(BLUEPRINT, SOURCE)
    assert len(res["accepted_questions"]) == 5
    assert res["dropped_duplicates"] == 0
    assert {q.question_type for q in res["accepted_questions"]} == {"MULTIPLE_CHOICE", "SHORT_ANSWER"}


# Criterion 1: blueprint topics and source text are passed to the LLM
def test_prompt_contains_blueprint_and_source(monkeypatch):
    cap = []
    _patch_llm(monkeypatch, _five(), cap)
    gen.generate_exam_questions(BLUEPRINT, SOURCE)
    assert len(cap) == 1
    assert "Thermodynamics" in cap[0] and "Kinematics" in cap[0]
    assert "0.6" in cap[0]
    assert "Carnot engine" in cap[0]


# Criterion 1: markdown-fenced JSON is handled
def test_fenced_json_response(monkeypatch):
    _patch_llm(monkeypatch, "```json\n" + json.dumps(_five()) + "\n```")
    res = gen.generate_exam_questions(BLUEPRINT, SOURCE)
    assert len(res["accepted_questions"]) == 5


# Criterion 1: invalid output (wrong count) is rejected
def test_wrong_question_count_rejected(monkeypatch):
    data = _five()
    data["questions"] = data["questions"][:4]
    _patch_llm(monkeypatch, data)
    with pytest.raises(gen.GenerationError):
        gen.generate_exam_questions(BLUEPRINT, SOURCE)


# Criterion 1: MC with wrong option count rejected
def test_mc_option_count_validation(monkeypatch):
    data = _five()
    data["questions"][0]["options"] = ["a", "b", "c"]
    _patch_llm(monkeypatch, data)
    with pytest.raises(gen.GenerationError):
        gen.generate_exam_questions(BLUEPRINT, SOURCE)


# Criterion 1: MC correct option must be among options
def test_mc_correct_option_must_match(monkeypatch):
    data = _five()
    data["questions"][0]["correct_option"] = "ZZZ"
    _patch_llm(monkeypatch, data)
    with pytest.raises(gen.GenerationError):
        gen.generate_exam_questions(BLUEPRINT, SOURCE)


# Criterion 1: short answer requires model answer
def test_short_answer_needs_model_answer(monkeypatch):
    data = _five()
    data["questions"][2]["model_answer"] = "  "
    _patch_llm(monkeypatch, data)
    with pytest.raises(gen.GenerationError):
        gen.generate_exam_questions(BLUEPRINT, SOURCE)


# Criterion 1: invalid difficulty rejected
def test_invalid_difficulty_rejected(monkeypatch):
    data = _five()
    data["questions"][0]["difficulty"] = "impossible"
    _patch_llm(monkeypatch, data)
    with pytest.raises(gen.GenerationError):
        gen.generate_exam_questions(BLUEPRINT, SOURCE)


# Criterion 1: non-JSON and LLM exceptions surface as GenerationError
def test_bad_json_and_llm_failure(monkeypatch):
    _patch_llm(monkeypatch, "not json at all")
    with pytest.raises(gen.GenerationError):
        gen.generate_exam_questions(BLUEPRINT, SOURCE)
    _patch_llm(monkeypatch, RuntimeError("boom"))
    with pytest.raises(gen.GenerationError):
        gen.generate_exam_questions(BLUEPRINT, SOURCE)


# Criterion 2: exact copy of source line is flagged
def test_exact_duplicate_detected():
    assert gen.is_verbatim_duplicate(
        "Calculate the final temperature of a gas compressed adiabatically from 300 K.", SOURCE
    )


# Criterion 2: case/whitespace variations still flagged
def test_case_whitespace_duplicate_detected():
    p = "  CALCULATE   the final temperature of a gas   compressed adiabatically from 300 K  "
    assert gen.is_verbatim_duplicate(p, SOURCE)


# Criterion 2: near-verbatim (one word changed) flagged
def test_near_duplicate_detected():
    p = "Calculate the final temperature of a gas compressed adiabatically from 350 K."
    assert gen.is_verbatim_duplicate(p, SOURCE)


# Criterion 2: duplicate inside a sentence (not whole line) is flagged
def test_sentence_level_duplicate_detected():
    src = "Intro text here. The rate of heat transfer through a wall depends on conductivity. More text follows."
    assert gen.is_verbatim_duplicate(
        "The rate of heat transfer through a wall depends on conductivity", src
    )


# Criterion 2: novel question is not flagged
def test_novel_question_not_flagged():
    p = "Why does a refrigerator require external work to move heat from cold to hot?"
    assert not gen.is_verbatim_duplicate(p, SOURCE)


# Criterion 2: empty inputs are not flagged
def test_empty_inputs_not_flagged():
    assert not gen.is_verbatim_duplicate("", SOURCE)
    assert not gen.is_verbatim_duplicate("Something long enough here", "")


# Criterion 2: pipeline drops duplicates and counts them
def test_pipeline_drops_duplicates(monkeypatch):
    prompts = [
        "Calculate the final temperature of a gas compressed adiabatically from 300 K.",
        "What is the efficiency of a Carnot engine operating between two reservoirs?",
        "Describe how a projectile's horizontal velocity behaves without drag.",
        "Which law relates net force on a body to its acceleration and mass?",
        "Summarise the role of the second law in heat engine efficiency limits.",
    ]
    _patch_llm(monkeypatch, _five(prompts))
    res = gen.generate_exam_questions(BLUEPRINT, SOURCE)
    assert res["dropped_duplicates"] == 2
    assert len(res["accepted_questions"]) == 3
    for q in res["accepted_questions"]:
        assert "Carnot" not in q.prompt and "adiabatically from 300" not in q.prompt


# Criterion 2: duplicates beyond the 15000-char prompt window are still caught
def test_duplicate_beyond_prompt_window(monkeypatch):
    filler = ("Lorem ipsum filler about nothing in particular. " * 400) + "\n"
    dup = "Calculate the final temperature of a gas compressed adiabatically from 300 K."
    src = filler + dup
    assert len(filler) > 15000
    prompts = [dup] + _five()["questions"][1]["prompt"].split("|")[:1] * 0
    data = _five()
    data["questions"][0]["prompt"] = dup
    _patch_llm(monkeypatch, data)
    res = gen.generate_exam_questions(BLUEPRINT, src)
    assert res["dropped_duplicates"] == 1
    assert len(res["accepted_questions"]) == 4


# ---------- API / progress tests ----------

def _client_setup(tmp_path, monkeypatch):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from pilot.app.backend.blueprints import ExamBlueprint
    from pilot.app.backend.models import Document

    monkeypatch.setenv("PILOT_DATA_DIR", str(tmp_path))
    app = main.create_app(db_url=f"sqlite:///{tmp_path / 'db.sqlite'}")
    client = TestClient(app)
    client.__enter__()
    sf = app.state.session_factory
    with sf() as s:
        user = main.ensure_demo_user(s)
        doc = Document(
            id="doc1", user_id=user.id, title="t", doc_type="EXAM_SAMPLE",
            storage_path=str(tmp_path / "x.txt"), parsed_text=SOURCE, status="PARSED",
        )
        s.add(doc)
        s.commit()
        bp = ExamBlueprint(
            id="bp1", document_id="doc1", user_id=user.id,
            blueprint_json=json.dumps(BLUEPRINT),
        )
        s.add(bp)
        s.commit()
    return client


# Criterion 3: generate returns job id and status reports in-progress state
def test_progress_generating_state(tmp_path, monkeypatch):
    client = _client_setup(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(main, "run_exam_generation_task", lambda *a, **k: None)
        r = client.post("/api/v1/exams/generate", json={"source_blueprint_id": "bp1"})
        assert r.status_code == 202
        job = r.json()["job_id"]
        st = client.get(f"/api/v1/exams/{job}/status")
        assert st.status_code == 200
        body = st.json()
        assert body["status"] == "GENERATING"
        assert body["message"]
        assert body["questions_ready"] == 0
        # detail not available while generating
        assert client.get(f"/api/v1/exams/{job}").status_code == 409
    finally:
        client.__exit__(None, None, None)


# Criterion 3: full pipeline reaches READY and reports counts
def test_progress_ready_and_detail(tmp_path, monkeypatch):
    client = _client_setup(tmp_path, monkeypatch)
    try:
        _patch_llm(monkeypatch, _five())
        r = client.post("/api/v1/exams/generate", json={"source_blueprint_id": "bp1"})
        job = r.json()["job_id"]
        st = client.get(f"/api/v1/exams/{job}/status").json()
        assert st["status"] == "READY"
        assert st["questions_ready"] == 5
        assert st["dropped_duplicates"] == 0
        d = client.get(f"/api/v1/exams/{job}")
        assert d.status_code == 200
        body = d.json()
        assert body["total_questions"] == 5
        orders = [q["sequence_order"] for q in body["questions"]]
        assert orders == sorted(orders) and len(set(orders)) == 5
        raw = d.text
        assert "correct_option" not in raw and "model_answer" not in raw
        mcs = [q for q in body["questions"] if q["question_type"] == "MULTIPLE_CHOICE"]
        assert all(len(q["options"]) == 4 for q in mcs)
    finally:
        client.__exit__(None, None, None)


# Criterion 3: duplicates filtered in pipeline are reported in status
def test_status_reports_dropped_duplicates(tmp_path, monkeypatch):
    client = _client_setup(tmp_path, monkeypatch)
    try:
        data = _five()
        data["questions"][0]["prompt"] = (
            "Calculate the final temperature of a gas compressed adiabatically from 300 K."
        )
        _patch_llm(monkeypatch, data)
        job = client.post("/api/v1/exams/generate", json={"source_blueprint_id": "bp1"}).json()["job_id"]
        st = client.get(f"/api/v1/exams/{job}/status").json()
        assert st["status"] == "READY"
        assert st["dropped_duplicates"] == 1
        assert st["questions_ready"] == 4
    finally:
        client.__exit__(None, None, None)


# Criterion 3: failure state is reported (all duplicates) rather than hanging
def test_status_failed_when_all_duplicates(tmp_path, monkeypatch):
    client = _client_setup(tmp_path, monkeypatch)
    try:
        lines = [
            "Calculate the final temperature of a gas compressed adiabatically from 300 K.",
            "Question: What is the efficiency of a Carnot engine operating between two reservoirs?",
            "Kinematics is the study of motion without forces.",
            "Calculate the final temperature of a gas compressed adiabatically from 300 K.",
            "Kinematics is the study of motion without forces.",
        ]
        _patch_llm(monkeypatch, _five(lines))
        job = client.post("/api/v1/exams/generate", json={"source_blueprint_id": "bp1"}).json()["job_id"]
        st = client.get(f"/api/v1/exams/{job}/status").json()
        assert st["status"] == "FAILED"
        assert st["dropped_duplicates"] == 5
        assert st["questions_ready"] == 0
    finally:
        client.__exit__(None, None, None)


# Criterion 3: LLM failure yields FAILED status, not stuck GENERATING
def test_status_failed_on_llm_error(tmp_path, monkeypatch):
    client = _client_setup(tmp_path, monkeypatch)
    try:
        _patch_llm(monkeypatch, RuntimeError("down"))
        job = client.post("/api/v1/exams/generate", json={"source_blueprint_id": "bp1"}).json()["job_id"]
        st = client.get(f"/api/v1/exams/{job}/status").json()
        assert st["status"] == "FAILED"
        assert st["message"]
    finally:
        client.__exit__(None, None, None)


# Criterion 3: unknown ids return 404
def test_unknown_ids_404(tmp_path, monkeypatch):
    client = _client_setup(tmp_path, monkeypatch)
    try:
        assert client.post("/api/v1/exams/generate", json={"source_blueprint_id": "nope"}).status_code == 404
        assert client.get("/api/v1/exams/nope/status").status_code == 404
        assert client.get("/api/v1/exams/nope").status_code == 404
    finally:
        client.__exit__(None, None, None)
