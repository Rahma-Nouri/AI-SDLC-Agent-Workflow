import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from pilot.app.backend.blueprints import ExamBlueprint
from pilot.app.backend.exams import ExamQuestion
from pilot.app.backend.generation import is_verbatim_duplicate
from pilot.app.backend.llm_client import LLMConnectionError
from pilot.app.backend.main import DEMO_USER_EMAIL, create_app
from pilot.app.backend.models import Document, GeneratedExam, User


class TestExamGenerationPipeline(unittest.TestCase):
    def setUp(self):
        self.original_pilot_data_dir = os.environ.get("PILOT_DATA_DIR")
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.db_path = self.temp_path / "test_generation.db"
        self.db_url = f"sqlite:///{self.db_path.resolve()}"
        os.environ["PILOT_DATA_DIR"] = str(self.temp_path)

        self.app = create_app(db_url=self.db_url)
        self.client_context = TestClient(self.app)
        self.client = self.client_context.__enter__()

    def tearDown(self):
        self.client_context.__exit__(None, None, None)
        self.temp_dir.cleanup()
        if self.original_pilot_data_dir is not None:
            os.environ["PILOT_DATA_DIR"] = self.original_pilot_data_dir
        else:
            os.environ.pop("PILOT_DATA_DIR", None)

    def _create_sample_blueprint(self, source_text: str = "Question 1: Explain LRU cache replacement.") -> str:
        session_factory = self.app.state.session_factory
        with session_factory() as session:
            user = session.query(User).filter_by(email=DEMO_USER_EMAIL).first()
            doc = Document(
                user_id=user.id,
                title="OS Exam Sample",
                doc_type="EXAM_SAMPLE",
                parsed_text=source_text,
                status="PARSED",
            )
            session.add(doc)
            session.commit()
            session.refresh(doc)

            blueprint_data = {
                "topics": [
                    {"name": "Memory Management", "share": 0.6},
                    {"name": "Virtual Memory", "share": 0.4},
                ],
                "question_types": ["MULTIPLE_CHOICE", "SHORT_ANSWER"],
                "questions": [
                    {
                        "summary": "LRU Cache replacement",
                        "topic": "Memory Management",
                        "question_type": "SHORT_ANSWER",
                        "difficulty": "intermediate",
                    }
                ],
                "format_notes": "Midterm format",
            }
            bp = ExamBlueprint(
                document_id=doc.id,
                user_id=user.id,
                blueprint_json=json.dumps(blueprint_data),
            )
            session.add(bp)
            session.commit()
            session.refresh(bp)
            return bp.id

    def test_full_generation_flow_202_to_ready_and_frontend_shape(self):
        bp_id = self._create_sample_blueprint()
        mock_questions_payload = json.dumps({
            "questions": [
                {
                    "question_type": "MULTIPLE_CHOICE",
                    "prompt": "What does a TLB cache in a CPU?",
                    "options": ["Virtual-to-physical address mappings", "ALU flags", "Instruction opcodes", "Disk blocks"],
                    "correct_option": "Virtual-to-physical address mappings",
                    "model_answer": None,
                    "difficulty": "intermediate",
                    "topic": "Virtual Memory",
                    "points": 5,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Define thrashing in virtual memory systems.",
                    "options": None,
                    "correct_option": None,
                    "model_answer": "Thrashing occurs when excessive paging causes page faults to dominate CPU utilization.",
                    "difficulty": "intermediate",
                    "topic": "Virtual Memory",
                    "points": 10,
                },
                {
                    "question_type": "MULTIPLE_CHOICE",
                    "prompt": "Which allocation method suffers from external fragmentation?",
                    "options": ["Contiguous allocation", "Paging", "Segmentation", "Inverted page tables"],
                    "correct_option": "Contiguous allocation",
                    "model_answer": None,
                    "difficulty": "basic",
                    "topic": "Memory Management",
                    "points": 5,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "How does spatial locality affect page fault frequency?",
                    "options": None,
                    "correct_option": None,
                    "model_answer": "High spatial locality lowers page faults because consecutively accessed addresses share pages.",
                    "difficulty": "advanced",
                    "topic": "Memory Management",
                    "points": 10,
                },
                {
                    "question_type": "MULTIPLE_CHOICE",
                    "prompt": "What is the primary role of the dirty bit in page table entries?",
                    "options": ["Indicate modified page", "Lock memory block", "Track access count", "Prevent read access"],
                    "correct_option": "Indicate modified page",
                    "model_answer": None,
                    "difficulty": "basic",
                    "topic": "Virtual Memory",
                    "points": 5,
                },
            ]
        })

        with patch("pilot.app.backend.generation.generate_text", return_value=mock_questions_payload):
            resp = self.client.post("/api/v1/exams/generate", json={"source_blueprint_id": bp_id})
            self.assertEqual(resp.status_code, 202)
            data = resp.json()
            self.assertIn("job_id", data)
            job_id = data["job_id"]

            # Poll status
            status_resp = self.client.get(f"/api/v1/exams/{job_id}/status")
            self.assertEqual(status_resp.status_code, 200)
            status_data = status_resp.json()
            self.assertEqual(status_data["status"], "READY")
            self.assertEqual(status_data["questions_ready"], 5)
            self.assertEqual(status_data["dropped_duplicates"], 0)
            self.assertEqual(status_data["dropped_invalid"], 0)

            # Retrieve exam in frontend shape
            exam_resp = self.client.get(f"/api/v1/exams/{job_id}")
            self.assertEqual(exam_resp.status_code, 200)
            exam_data = exam_resp.json()
            self.assertEqual(exam_data["exam_id"], job_id)
            self.assertEqual(exam_data["total_questions"], 5)
            self.assertEqual(len(exam_data["questions"]), 5)

            first_q = exam_data["questions"][0]
            self.assertIn("question_id", first_q)
            self.assertEqual(first_q["sequence_order"], 1)
            self.assertEqual(first_q["question_type"], "MULTIPLE_CHOICE")
            self.assertEqual(len(first_q["options"]), 4)

            # Validate answers are completely stripped from frontend response
            raw_text_response = exam_resp.text
            self.assertNotIn("correct_option", raw_text_response)
            self.assertNotIn("model_answer", raw_text_response)

            # Validate topic and difficulty persisted in DB
            session_factory = self.app.state.session_factory
            with session_factory() as session:
                db_qs = session.query(ExamQuestion).filter_by(exam_id=job_id).order_by(ExamQuestion.sequence_order).all()
                self.assertEqual(len(db_qs), 5)
                self.assertEqual(db_qs[0].topic, "Virtual Memory")
                self.assertEqual(db_qs[0].difficulty, "intermediate")

    def test_answers_never_appear_in_exam_detail(self):
        bp_id = self._create_sample_blueprint()
        mock_payload = json.dumps({
            "questions": [
                {
                    "question_type": "MULTIPLE_CHOICE",
                    "prompt": "Prompt 1",
                    "options": ["Alpha", "Beta", "Gamma", "Delta"],
                    "correct_option": "Alpha",
                    "model_answer": None,
                    "difficulty": "basic",
                    "topic": "Virtual Memory",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Prompt 2",
                    "options": None,
                    "correct_option": None,
                    "model_answer": "SuperSecretModelAnswerTextXYZ",
                    "difficulty": "intermediate",
                    "topic": "Memory Management",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Prompt 3",
                    "options": None,
                    "correct_option": None,
                    "model_answer": "Model Answer 3",
                    "difficulty": "intermediate",
                    "topic": "Memory Management",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Prompt 4",
                    "options": None,
                    "correct_option": None,
                    "model_answer": "Model Answer 4",
                    "difficulty": "intermediate",
                    "topic": "Memory Management",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Prompt 5",
                    "options": None,
                    "correct_option": None,
                    "model_answer": "Model Answer 5",
                    "difficulty": "intermediate",
                    "topic": "Memory Management",
                    "points": 10,
                },
            ]
        })

        with patch("pilot.app.backend.generation.generate_text", return_value=mock_payload):
            resp = self.client.post("/api/v1/exams/generate", json={"source_blueprint_id": bp_id})
            job_id = resp.json()["job_id"]
            exam_resp = self.client.get(f"/api/v1/exams/{job_id}")
            self.assertEqual(exam_resp.status_code, 200)
            self.assertNotIn("SuperSecretModelAnswerTextXYZ", exam_resp.text)
            self.assertNotIn("correct_option", exam_resp.text)
            self.assertNotIn("model_answer", exam_resp.text)

    def test_near_verbatim_question_is_dropped_and_counted(self):
        source = "Question 1: Explain LRU cache replacement in operating systems."
        bp_id = self._create_sample_blueprint(source_text=source)

        mock_payload = json.dumps({
            "questions": [
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Explain LRU cache replacement in operating systems.",
                    "options": None,
                    "correct_option": None,
                    "model_answer": "Explanation here",
                    "difficulty": "intermediate",
                    "topic": "Memory Management",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Novel prompt about page tables.",
                    "options": None,
                    "correct_option": None,
                    "model_answer": "Explanation 2",
                    "difficulty": "basic",
                    "topic": "Virtual Memory",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Novel prompt about demand segmentation.",
                    "options": None,
                    "correct_option": None,
                    "model_answer": "Explanation 3",
                    "difficulty": "basic",
                    "topic": "Memory Management",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Novel prompt about working set models.",
                    "options": None,
                    "correct_option": None,
                    "model_answer": "Explanation 4",
                    "difficulty": "advanced",
                    "topic": "Virtual Memory",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Novel prompt about Belady anomaly.",
                    "options": None,
                    "correct_option": None,
                    "model_answer": "Explanation 5",
                    "difficulty": "intermediate",
                    "topic": "Memory Management",
                    "points": 10,
                },
            ]
        })

        with patch("pilot.app.backend.generation.generate_text", return_value=mock_payload):
            resp = self.client.post("/api/v1/exams/generate", json={"source_blueprint_id": bp_id})
            job_id = resp.json()["job_id"]

            status_resp = self.client.get(f"/api/v1/exams/{job_id}/status")
            status_data = status_resp.json()
            self.assertEqual(status_data["status"], "READY")
            self.assertEqual(status_data["questions_ready"], 4)
            self.assertEqual(status_data["dropped_duplicates"], 1)
            self.assertEqual(status_data["dropped_invalid"], 0)

    def test_all_questions_duplicates_results_in_status_failed(self):
        source = "Explain LRU cache replacement in operating systems."
        bp_id = self._create_sample_blueprint(source_text=source)

        mock_payload = json.dumps({
            "questions": [
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Explain LRU cache replacement in operating systems.",
                    "options": None,
                    "correct_option": None,
                    "model_answer": "Model ans",
                    "difficulty": "intermediate",
                    "topic": "Memory Management",
                    "points": 10,
                }
                for _ in range(5)
            ]
        })

        with patch("pilot.app.backend.generation.generate_text", return_value=mock_payload):
            resp = self.client.post("/api/v1/exams/generate", json={"source_blueprint_id": bp_id})
            job_id = resp.json()["job_id"]

            status_resp = self.client.get(f"/api/v1/exams/{job_id}/status")
            status_data = status_resp.json()
            self.assertEqual(status_data["status"], "FAILED")
            self.assertEqual(status_data["dropped_duplicates"], 5)
            self.assertIn("duplicates", status_data["message"].lower())

    def test_invalid_json_gives_failed_status_and_never_leaks_key(self):
        bp_id = self._create_sample_blueprint()
        with patch("pilot.app.backend.generation.generate_text", return_value="Not a JSON object"):
            resp = self.client.post("/api/v1/exams/generate", json={"source_blueprint_id": bp_id})
            job_id = resp.json()["job_id"]

            status_resp = self.client.get(f"/api/v1/exams/{job_id}/status")
            status_data = status_resp.json()
            self.assertEqual(status_data["status"], "FAILED")
            self.assertNotIn("API_KEY", status_resp.text)

    def test_unknown_blueprint_returns_404(self):
        resp = self.client.post("/api/v1/exams/generate", json={"source_blueprint_id": "nonexistent-bp"})
        self.assertEqual(resp.status_code, 404)

    def test_exam_not_ready_returns_409(self):
        bp_id = self._create_sample_blueprint()
        session_factory = self.app.state.session_factory
        with session_factory() as session:
            user = session.query(User).filter_by(email=DEMO_USER_EMAIL).first()
            exam = GeneratedExam(
                user_id=user.id,
                source_blueprint_id=bp_id,
                title="In-Progress Exam",
                status="GENERATING",
            )
            session.add(exam)
            session.commit()
            session.refresh(exam)
            exam_id = exam.id

        resp = self.client.get(f"/api/v1/exams/{exam_id}")
        self.assertEqual(resp.status_code, 409)

    def test_difflib_similarity_checker(self):
        source = "Describe the function of the Program Counter in computer architecture."
        exact = "Describe the function of the Program Counter in computer architecture."
        different = "Calculate the page table size given a 32-bit virtual address."

        self.assertTrue(is_verbatim_duplicate(exact, source))
        self.assertFalse(is_verbatim_duplicate(different, source))

    def test_four_and_six_questions_accepted(self):
        bp_id = self._create_sample_blueprint()
        # Test 4 questions payload
        four_payload = json.dumps({
            "questions": [
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": f"Novel question {i}?",
                    "options": None,
                    "correct_option": None,
                    "model_answer": f"Answer {i}",
                    "difficulty": "basic",
                    "topic": "Memory Management",
                    "points": 10,
                }
                for i in range(4)
            ]
        })
        with patch("pilot.app.backend.generation.generate_text", return_value=four_payload):
            resp = self.client.post("/api/v1/exams/generate", json={"source_blueprint_id": bp_id})
            job_id = resp.json()["job_id"]
            status_resp = self.client.get(f"/api/v1/exams/{job_id}/status")
            self.assertEqual(status_resp.json()["status"], "READY")
            self.assertEqual(status_resp.json()["questions_ready"], 4)

        # Test 6 questions payload
        six_payload = json.dumps({
            "questions": [
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": f"Another question {i}?",
                    "options": None,
                    "correct_option": None,
                    "model_answer": f"Answer {i}",
                    "difficulty": "intermediate",
                    "topic": "Virtual Memory",
                    "points": 5,
                }
                for i in range(6)
            ]
        })
        with patch("pilot.app.backend.generation.generate_text", return_value=six_payload):
            resp2 = self.client.post("/api/v1/exams/generate", json={"source_blueprint_id": bp_id})
            job_id2 = resp2.json()["job_id"]
            status_resp2 = self.client.get(f"/api/v1/exams/{job_id2}/status")
            self.assertEqual(status_resp2.json()["status"], "READY")
            self.assertEqual(status_resp2.json()["questions_ready"], 6)

    def test_one_invalid_question_dropped_and_rest_saved(self):
        bp_id = self._create_sample_blueprint()
        mixed_payload = json.dumps({
            "questions": [
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Valid prompt 1",
                    "model_answer": "Answer 1",
                    "difficulty": "basic",
                    "topic": "Virtual Memory",
                    "points": 10,
                },
                {
                    "question_type": "MULTIPLE_CHOICE",
                    # Invalid: only 2 options instead of 4
                    "prompt": "Broken question with 2 options",
                    "options": ["Opt1", "Opt2"],
                    "correct_option": "Opt1",
                    "difficulty": "basic",
                    "topic": "Virtual Memory",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Valid prompt 2",
                    "model_answer": "Answer 2",
                    "difficulty": "intermediate",
                    "topic": "Memory Management",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Valid prompt 3",
                    "model_answer": "Answer 3",
                    "difficulty": "basic",
                    "topic": "Virtual Memory",
                    "points": 10,
                },
            ]
        })
        with patch("pilot.app.backend.generation.generate_text", return_value=mixed_payload):
            resp = self.client.post("/api/v1/exams/generate", json={"source_blueprint_id": bp_id})
            job_id = resp.json()["job_id"]
            status_resp = self.client.get(f"/api/v1/exams/{job_id}/status")
            status_data = status_resp.json()
            self.assertEqual(status_data["status"], "READY")
            self.assertEqual(status_data["questions_ready"], 3)
            self.assertEqual(status_data["dropped_invalid"], 1)

    def test_letter_b_becomes_option_text(self):
        bp_id = self._create_sample_blueprint()
        payload = json.dumps({
            "questions": [
                {
                    "question_type": "MULTIPLE_CHOICE",
                    "prompt": "Choose the correct option letter",
                    "options": ["Option One", "Option Two", "Option Three", "Option Four"],
                    "correct_option": "B",
                    "difficulty": "intermediate",
                    "topic": "Memory Management",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Short q1",
                    "model_answer": "A1",
                    "difficulty": "basic",
                    "topic": "Memory Management",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Short q2",
                    "model_answer": "A2",
                    "difficulty": "basic",
                    "topic": "Memory Management",
                    "points": 10,
                },
            ]
        })
        with patch("pilot.app.backend.generation.generate_text", return_value=payload):
            resp = self.client.post("/api/v1/exams/generate", json={"source_blueprint_id": bp_id})
            job_id = resp.json()["job_id"]
            session_factory = self.app.state.session_factory
            with session_factory() as session:
                mc_q = session.query(ExamQuestion).filter_by(exam_id=job_id, sequence_order=1).first()
                self.assertIsNotNone(mc_q)
                self.assertEqual(mc_q.correct_option, "Option Two")

    def test_short_answer_with_options_saved_with_null(self):
        bp_id = self._create_sample_blueprint()
        payload = json.dumps({
            "questions": [
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Short answer that LLM gave extraneous options to",
                    "options": ["Opt1", "Opt2", "Opt3", "Opt4"],
                    "correct_option": "Opt1",
                    "model_answer": "Model answer here",
                    "difficulty": "basic",
                    "topic": "Virtual Memory",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Second short question",
                    "model_answer": "Ans 2",
                    "difficulty": "basic",
                    "topic": "Virtual Memory",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Third short question",
                    "model_answer": "Ans 3",
                    "difficulty": "basic",
                    "topic": "Virtual Memory",
                    "points": 10,
                },
            ]
        })
        with patch("pilot.app.backend.generation.generate_text", return_value=payload):
            resp = self.client.post("/api/v1/exams/generate", json={"source_blueprint_id": bp_id})
            job_id = resp.json()["job_id"]
            session_factory = self.app.state.session_factory
            with session_factory() as session:
                q = session.query(ExamQuestion).filter_by(exam_id=job_id, sequence_order=1).first()
                self.assertIsNotNone(q)
                self.assertIsNone(q.options_json)
                self.assertIsNone(q.correct_option)

    def test_duplicate_options_in_multiple_choice_rejected(self):
        bp_id = self._create_sample_blueprint()
        payload = json.dumps({
            "questions": [
                {
                    "question_type": "MULTIPLE_CHOICE",
                    "prompt": "MC with duplicate options",
                    "options": ["SameOption", "SameOption", "Other1", "Other2"],
                    "correct_option": "SameOption",
                    "difficulty": "basic",
                    "topic": "Memory Management",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Short q1",
                    "model_answer": "A1",
                    "difficulty": "basic",
                    "topic": "Memory Management",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Short q2",
                    "model_answer": "A2",
                    "difficulty": "basic",
                    "topic": "Memory Management",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Short q3",
                    "model_answer": "A3",
                    "difficulty": "basic",
                    "topic": "Memory Management",
                    "points": 10,
                },
            ]
        })
        with patch("pilot.app.backend.generation.generate_text", return_value=payload):
            resp = self.client.post("/api/v1/exams/generate", json={"source_blueprint_id": bp_id})
            job_id = resp.json()["job_id"]
            status_resp = self.client.get(f"/api/v1/exams/{job_id}/status")
            status_data = status_resp.json()
            self.assertEqual(status_data["status"], "READY")
            self.assertEqual(status_data["dropped_invalid"], 1)
            self.assertEqual(status_data["questions_ready"], 3)

    def test_unknown_topic_question_dropped(self):
        bp_id = self._create_sample_blueprint()
        # Blueprint only has 'Memory Management' and 'Virtual Memory'
        payload = json.dumps({
            "questions": [
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Question on unknown topic",
                    "model_answer": "Answer",
                    "difficulty": "basic",
                    "topic": "Quantum Computing",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Valid topic question 1",
                    "model_answer": "Answer 1",
                    "difficulty": "basic",
                    "topic": "  memory management  ",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Valid topic question 2",
                    "model_answer": "Answer 2",
                    "difficulty": "basic",
                    "topic": "VIRTUAL MEMORY",
                    "points": 10,
                },
                {
                    "question_type": "SHORT_ANSWER",
                    "prompt": "Valid topic question 3",
                    "model_answer": "Answer 3",
                    "difficulty": "basic",
                    "topic": "Virtual Memory",
                    "points": 10,
                },
            ]
        })
        with patch("pilot.app.backend.generation.generate_text", return_value=payload):
            resp = self.client.post("/api/v1/exams/generate", json={"source_blueprint_id": bp_id})
            job_id = resp.json()["job_id"]
            status_resp = self.client.get(f"/api/v1/exams/{job_id}/status")
            status_data = status_resp.json()
            self.assertEqual(status_data["status"], "READY")
            self.assertEqual(status_data["dropped_invalid"], 1)
            self.assertEqual(status_data["questions_ready"], 3)

    def test_exception_before_generation_ends_in_failed(self):
        bp_id = self._create_sample_blueprint()
        # Simulate an unexpected failure in generation function called by background task
        with patch("pilot.app.backend.main.generate_exam_questions", side_effect=ValueError("Simulated early parsing crash")):
            resp = self.client.post("/api/v1/exams/generate", json={"source_blueprint_id": bp_id})
            self.assertEqual(resp.status_code, 202)
            job_id = resp.json()["job_id"]
            status_resp = self.client.get(f"/api/v1/exams/{job_id}/status")
            status_data = status_resp.json()
            self.assertEqual(status_data["status"], "FAILED")
            self.assertNotEqual(status_data["status"], "GENERATING")
            self.assertNotIn("Simulated early parsing crash", status_data["message"])


if __name__ == "__main__":
    unittest.main()
