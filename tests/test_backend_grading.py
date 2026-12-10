import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from pilot.app.backend.exams import ExamQuestion
from pilot.app.backend.llm_client import LLMConnectionError
from pilot.app.backend.main import DEMO_USER_EMAIL, create_app
from pilot.app.backend.models import GeneratedExam, User
from pilot.app.backend.sessions import Evaluation, ExamSession, SessionAnswer


class TestGradingAndFeedbackEngine(unittest.TestCase):
    def setUp(self):
        self.original_pilot_data_dir = os.environ.get("PILOT_DATA_DIR")
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.db_path = self.temp_path / "test_grading.db"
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

    def _seed_ready_exam(self) -> str:
        session_factory = self.app.state.session_factory
        with session_factory() as session:
            user = session.query(User).filter_by(email=DEMO_USER_EMAIL).first()
            exam = GeneratedExam(
                user_id=user.id,
                title="Operating Systems Midterm",
                status="READY",
                is_adaptive=False,
            )
            session.add(exam)
            session.commit()
            session.refresh(exam)

            # Q1: Objective Multiple Choice (5 pts)
            q1 = ExamQuestion(
                exam_id=exam.id,
                sequence_order=1,
                question_type="MULTIPLE_CHOICE",
                prompt="Which algorithm suffers from Belady's anomaly?",
                options_json=json.dumps(["FIFO", "LRU", "Optimal", "Clock"]),
                correct_option="FIFO",
                points=5,
                topic="Virtual Memory",
                difficulty="basic",
            )
            # Q2: Objective Multiple Choice (5 pts)
            q2 = ExamQuestion(
                exam_id=exam.id,
                sequence_order=2,
                question_type="MULTIPLE_CHOICE",
                prompt="What does a TLB hit avoid?",
                options_json=json.dumps(["Main memory page table lookup", "ALU cycle", "Disk swap out", "Context switch"]),
                correct_option="Main memory page table lookup",
                points=5,
                topic="Virtual Memory",
                difficulty="intermediate",
            )
            # Q3: Subjective Short Answer (10 pts)
            q3 = ExamQuestion(
                exam_id=exam.id,
                sequence_order=3,
                question_type="SHORT_ANSWER",
                prompt="Explain thrashing in virtual memory systems.",
                options_json=None,
                correct_option=None,
                model_answer="Thrashing occurs when excessive paging activity causes the OS to spend more time servicing page faults than executing instructions.",
                points=10,
                topic="Virtual Memory",
                difficulty="intermediate",
            )
            # Q4: Subjective Short Answer (10 pts)
            q4 = ExamQuestion(
                exam_id=exam.id,
                sequence_order=4,
                question_type="SHORT_ANSWER",
                prompt="Differentiate spatial and temporal locality.",
                options_json=None,
                correct_option=None,
                model_answer="Spatial locality refers to accessing memory locations close to recently accessed ones; temporal locality refers to repeatedly accessing the same memory location.",
                points=10,
                topic="Memory Management",
                difficulty="intermediate",
            )
            session.add_all([q1, q2, q3, q4])
            session.commit()
            return exam.id

    def test_full_evaluation_flow_with_accurate_scores_and_report(self):
        exam_id = self._seed_ready_exam()
        session_factory = self.app.state.session_factory
        with session_factory() as session:
            qs = session.query(ExamQuestion).filter_by(exam_id=exam_id).order_by(ExamQuestion.sequence_order).all()
            q_ids = [q.question_id for q in qs]

        # 1. Start Session
        start_resp = self.client.post(f"/api/v1/exams/{exam_id}/sessions")
        self.assertEqual(start_resp.status_code, 201)
        session_id = start_resp.json()["session_id"]

        # 2. Save answers: Q1 correct, Q2 incorrect, Q3 answered, Q4 answered
        save_payload = {
            "answers": [
                {"question_id": q_ids[0], "student_answer": "  fifo  "},  # Case/whitespace test
                {"question_id": q_ids[1], "student_answer": "ALU cycle"},      # Incorrect
                {"question_id": q_ids[2], "student_answer": "Thrashing happens when the OS continuously swaps pages in and out."}, 
                {"question_id": q_ids[3], "student_answer": "Spatial is nearby memory, temporal is same item over time."}
            ]
        }
        save_resp = self.client.put(f"/api/v1/sessions/{session_id}/answers", json=save_payload)
        self.assertEqual(save_resp.status_code, 200)
        self.assertEqual(save_resp.json()["status"], "SAVED")

        # 3. Submit and evaluate with mocked batch LLM for short answers
        mock_llm_json = json.dumps({
            "evaluations": [
                {
                    "question_id": q_ids[2],
                    "score": 9,
                    "feedback": "Excellent description of thrashing. Captures high swapping load well.",
                    "comparison_to_model_answer": "Very close to the reference model answer."
                },
                {
                    "question_id": q_ids[3],
                    "score": 8,
                    "feedback": "Clear distinction of locality aspects. Missing explicit mention of cache line implications.",
                    "comparison_to_model_answer": "Accurately differentiates spatial and temporal definitions."
                }
            ]
        })

        with patch("pilot.app.backend.grading.generate_text", return_value=mock_llm_json) as mock_gen:
            submit_resp = self.client.post(f"/api/v1/sessions/{session_id}/submit")
            self.assertEqual(submit_resp.status_code, 202)
            job_id = submit_resp.json()["job_id"]

            # Single batch LLM call check
            mock_gen.assert_called_once()
            sent_prompt = mock_gen.call_args[0][0]
            self.assertIn(q_ids[2], sent_prompt)
            self.assertIn(q_ids[3], sent_prompt)

            # Poll evaluation endpoint
            eval_resp = self.client.get(f"/api/v1/evaluations/{job_id}")
            self.assertEqual(eval_resp.status_code, 200)
            eval_data = eval_resp.json()
            self.assertEqual(eval_data["status"], "DONE")
            report = eval_data["report"]
            self.assertIsNotNone(report)
            self.assertEqual(report["session_id"], session_id)
            self.assertEqual(report["max_score"], 30)  # 5 + 5 + 10 + 10
            # total = 5 (Q1 correct) + 0 (Q2 incorrect) + 9 (Q3) + 8 (Q4) = 22
            self.assertEqual(report["total_score"], 22)

            eval_items = {e["question_id"]: e for e in report["evaluations"]}
            self.assertEqual(eval_items[q_ids[0]]["score"], 5)
            self.assertTrue(eval_items[q_ids[0]]["correct"])
            self.assertEqual(eval_items[q_ids[1]]["score"], 0)
            self.assertFalse(eval_items[q_ids[1]]["correct"])
            self.assertEqual(eval_items[q_ids[2]]["score"], 9)
            self.assertIn("Captures high swapping load", eval_items[q_ids[2]]["feedback"])
            self.assertEqual(eval_items[q_ids[3]]["score"], 8)

    def test_objective_questions_graded_with_zero_llm_calls(self):
        session_factory = self.app.state.session_factory
        with session_factory() as session:
            user = session.query(User).filter_by(email=DEMO_USER_EMAIL).first()
            exam = GeneratedExam(user_id=user.id, title="MC Only Exam", status="READY")
            session.add(exam)
            session.commit()
            q = ExamQuestion(
                exam_id=exam.id,
                sequence_order=1,
                question_type="MULTIPLE_CHOICE",
                prompt="Is Python interpreted?",
                options_json=json.dumps(["Yes", "No"]),
                correct_option="Yes",
                points=10,
            )
            session.add(q)
            session.commit()
            exam_id = exam.id
            q_id = q.question_id

        start_resp = self.client.post(f"/api/v1/exams/{exam_id}/sessions")
        session_id = start_resp.json()["session_id"]

        self.client.put(f"/api/v1/sessions/{session_id}/answers", json={
            "answers": [{"question_id": q_id, "student_answer": "Yes"}]
        })

        with patch("pilot.app.backend.grading.generate_text") as mock_gen:
            submit_resp = self.client.post(f"/api/v1/sessions/{session_id}/submit")
            self.assertEqual(submit_resp.status_code, 202)
            job_id = submit_resp.json()["job_id"]

            mock_gen.assert_not_called()
            eval_resp = self.client.get(f"/api/v1/evaluations/{job_id}")
            report = eval_resp.json()["report"]
            self.assertEqual(report["total_score"], 10)
            self.assertEqual(report["max_score"], 10)
            self.assertTrue(report["evaluations"][0]["correct"])

    def test_empty_short_answer_scores_zero_without_llm(self):
        session_factory = self.app.state.session_factory
        with session_factory() as session:
            user = session.query(User).filter_by(email=DEMO_USER_EMAIL).first()
            exam = GeneratedExam(user_id=user.id, title="Short Answer Only", status="READY")
            session.add(exam)
            session.commit()
            q = ExamQuestion(
                exam_id=exam.id,
                sequence_order=1,
                question_type="SHORT_ANSWER",
                prompt="Explain paging.",
                model_answer="Paging is memory management scheme.",
                points=10,
            )
            session.add(q)
            session.commit()
            exam_id = exam.id
            q_id = q.question_id

        start_resp = self.client.post(f"/api/v1/exams/{exam_id}/sessions")
        session_id = start_resp.json()["session_id"]

        # Submit without saving any answer
        with patch("pilot.app.backend.grading.generate_text") as mock_gen:
            submit_resp = self.client.post(f"/api/v1/sessions/{session_id}/submit")
            self.assertEqual(submit_resp.status_code, 202)
            job_id = submit_resp.json()["job_id"]

            mock_gen.assert_not_called()
            eval_resp = self.client.get(f"/api/v1/evaluations/{job_id}")
            report = eval_resp.json()["report"]
            self.assertEqual(report["total_score"], 0)
            self.assertEqual(report["evaluations"][0]["score"], 0)
            self.assertIn("No answer was submitted", report["evaluations"][0]["feedback"])

    def test_answer_saving_overwrites_cleanly(self):
        exam_id = self._seed_ready_exam()
        session_factory = self.app.state.session_factory
        with session_factory() as session:
            q1 = session.query(ExamQuestion).filter_by(exam_id=exam_id, sequence_order=1).first()
            q1_id = q1.question_id

        start_resp = self.client.post(f"/api/v1/exams/{exam_id}/sessions")
        session_id = start_resp.json()["session_id"]

        # First save
        self.client.put(f"/api/v1/sessions/{session_id}/answers", json={
            "answers": [{"question_id": q1_id, "student_answer": "Initial Answer"}]
        })
        # Second save (overwrites)
        self.client.put(f"/api/v1/sessions/{session_id}/answers", json={
            "answers": [{"question_id": q1_id, "student_answer": "FIFO"}]
        })

        with session_factory() as session:
            all_records = session.query(SessionAnswer).filter_by(session_id=session_id, question_id=q1_id).all()
            self.assertEqual(len(all_records), 1)
            self.assertEqual(all_records[0].student_answer, "FIFO")

    def test_llm_failure_still_completes_done_report_preserving_objective_score(self):
        exam_id = self._seed_ready_exam()
        session_factory = self.app.state.session_factory
        with session_factory() as session:
            qs = session.query(ExamQuestion).filter_by(exam_id=exam_id).order_by(ExamQuestion.sequence_order).all()
            q_ids = [q.question_id for q in qs]

        start_resp = self.client.post(f"/api/v1/exams/{exam_id}/sessions")
        session_id = start_resp.json()["session_id"]

        self.client.put(f"/api/v1/sessions/{session_id}/answers", json={
            "answers": [
                {"question_id": q_ids[0], "student_answer": "FIFO"},  # 5 pts
                {"question_id": q_ids[2], "student_answer": "Some valid short answer."},
            ]
        })

        with patch("pilot.app.backend.grading.generate_text", side_effect=LLMConnectionError("LLM service timeout")):
            submit_resp = self.client.post(f"/api/v1/sessions/{session_id}/submit")
            self.assertEqual(submit_resp.status_code, 202)
            job_id = submit_resp.json()["job_id"]

            eval_resp = self.client.get(f"/api/v1/evaluations/{job_id}")
            self.assertEqual(eval_resp.status_code, 200)
            eval_data = eval_resp.json()
            self.assertEqual(eval_data["status"], "DONE")
            report = eval_data["report"]
            self.assertEqual(report["total_score"], 5)  # MC preserved

            eval_items = {e["question_id"]: e for e in report["evaluations"]}
            self.assertTrue(eval_items[q_ids[2]]["ai_feedback_unavailable"])
            self.assertIn("temporarily unavailable", eval_items[q_ids[2]]["feedback"])

    def test_invalid_llm_json_handled_resiliently(self):
        exam_id = self._seed_ready_exam()
        session_factory = self.app.state.session_factory
        with session_factory() as session:
            qs = session.query(ExamQuestion).filter_by(exam_id=exam_id).order_by(ExamQuestion.sequence_order).all()
            q_ids = [q.question_id for q in qs]

        start_resp = self.client.post(f"/api/v1/exams/{exam_id}/sessions")
        session_id = start_resp.json()["session_id"]

        self.client.put(f"/api/v1/sessions/{session_id}/answers", json={
            "answers": [
                {"question_id": q_ids[0], "student_answer": "FIFO"},  # 5 pts
                {"question_id": q_ids[2], "student_answer": "Valid attempt."},
            ]
        })

        with patch("pilot.app.backend.grading.generate_text", return_value="Not valid JSON at all"):
            submit_resp = self.client.post(f"/api/v1/sessions/{session_id}/submit")
            job_id = submit_resp.json()["job_id"]

            eval_resp = self.client.get(f"/api/v1/evaluations/{job_id}")
            self.assertEqual(eval_resp.json()["status"], "DONE")
            report = eval_resp.json()["report"]
            self.assertEqual(report["total_score"], 5)
            eval_items = {e["question_id"]: e for e in report["evaluations"]}
            self.assertTrue(eval_items[q_ids[2]]["ai_feedback_unavailable"])

    def test_validation_errors_404_409_422(self):
        # 404 for non-existent exam session creation
        resp = self.client.post("/api/v1/exams/non-existent-exam/sessions")
        self.assertEqual(resp.status_code, 404)

        # 409 when exam is not READY
        session_factory = self.app.state.session_factory
        with session_factory() as session:
            user = session.query(User).filter_by(email=DEMO_USER_EMAIL).first()
            generating_exam = GeneratedExam(user_id=user.id, title="Not Ready", status="GENERATING")
            session.add(generating_exam)
            session.commit()
            gen_exam_id = generating_exam.id

        resp = self.client.post(f"/api/v1/exams/{gen_exam_id}/sessions")
        self.assertEqual(resp.status_code, 409)

        # 404 for unknown session answer saving
        resp = self.client.put("/api/v1/sessions/unknown-session/answers", json={"answers": []})
        self.assertEqual(resp.status_code, 404)

        # 422 when question_id does not belong to the exam
        exam_id = self._seed_ready_exam()
        start_resp = self.client.post(f"/api/v1/exams/{exam_id}/sessions")
        session_id = start_resp.json()["session_id"]

        resp = self.client.put(f"/api/v1/sessions/{session_id}/answers", json={
            "answers": [{"question_id": "unrelated-question-id", "student_answer": "A"}]
        })
        self.assertEqual(resp.status_code, 422)

        # 409 submitting an already submitted session
        with patch("pilot.app.backend.grading.generate_text", return_value=json.dumps({"evaluations": []})):
            submit_resp = self.client.post(f"/api/v1/sessions/{session_id}/submit")
            self.assertEqual(submit_resp.status_code, 202)

            repeat_submit = self.client.post(f"/api/v1/sessions/{session_id}/submit")
            self.assertEqual(repeat_submit.status_code, 409)

            # 409 saving answers to submitted session
            save_after_submit = self.client.put(f"/api/v1/sessions/{session_id}/answers", json={"answers": []})
            self.assertEqual(save_after_submit.status_code, 409)

    def test_no_answer_leak_before_submission(self):
        exam_id = self._seed_ready_exam()
        exam_detail = self.client.get(f"/api/v1/exams/{exam_id}")
        self.assertEqual(exam_detail.status_code, 200)
        exam_json = exam_detail.json()
        self.assertIn("questions", exam_json)
        for q in exam_json["questions"]:
            self.assertNotIn("correct_option", q)
            self.assertNotIn("model_answer", q)

        raw_text = exam_detail.text
        self.assertNotIn("Thrashing occurs when excessive paging activity causes the OS to spend more time servicing page faults than executing instructions.", raw_text)
        self.assertNotIn("Spatial locality refers to accessing memory locations close to recently accessed ones; temporal locality refers to repeatedly accessing the same memory location.", raw_text)
        self.assertNotIn("correct_option", raw_text)
        self.assertNotIn("model_answer", raw_text)


if __name__ == "__main__":
    unittest.main()
