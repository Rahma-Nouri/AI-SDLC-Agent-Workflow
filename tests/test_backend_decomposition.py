import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from pilot.app.backend.blueprints import ExamBlueprint
from pilot.app.backend.llm_client import LLMConnectionError
from pilot.app.backend.main import DEMO_USER_EMAIL, create_app
from pilot.app.backend.models import Document, User


class TestStructuralDecompositionBackend(unittest.TestCase):
    def setUp(self):
        self.original_pilot_data_dir = os.environ.get("PILOT_DATA_DIR")
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.db_path = self.temp_path / "test_decomposition.db"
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

    def _create_test_document(self, status: str = "PARSED", parsed_text: str = "Q1: Explain LRU cache.") -> str:
        session_factory = self.app.state.session_factory
        with session_factory() as session:
            user = session.query(User).filter_by(email=DEMO_USER_EMAIL).first()
            doc = Document(
                user_id=user.id,
                title="Operating Systems Midterm",
                doc_type="EXAM_SAMPLE",
                parsed_text=parsed_text if status == "PARSED" else None,
                status=status,
            )
            session.add(doc)
            session.commit()
            session.refresh(doc)
            return doc.id

    def test_prompt_sent_to_generate_text_contains_parsed_text(self):
        doc_id = self._create_test_document(status="PARSED", parsed_text="UniqueTextKernelSchedulingAlgorithm")
        valid_llm_json = json.dumps({
            "topics": [{"name": "Scheduling", "share": 1.0}],
            "question_types": ["SHORT_ANSWER"],
            "questions": [{
                "summary": "Analyze scheduler latency",
                "topic": "Scheduling",
                "question_type": "SHORT_ANSWER",
                "difficulty": "intermediate"
            }],
            "format_notes": "Section 1 only"
        })

        with patch("pilot.app.backend.analysis.generate_text", return_value=valid_llm_json) as mock_gen:
            resp = self.client.post(f"/api/v1/documents/{doc_id}/analysis")
            self.assertEqual(resp.status_code, 201)
            mock_gen.assert_called_once()
            sent_prompt = mock_gen.call_args[0][0]
            self.assertIn("UniqueTextKernelSchedulingAlgorithm", sent_prompt)
            self.assertIn("Answer with JSON only.", sent_prompt)

    def test_valid_json_is_saved_and_returned_by_get(self):
        doc_id = self._create_test_document(status="PARSED", parsed_text="Sample Database Exam")
        llm_response = json.dumps({
            "topics": [
                {"name": "Normalization", "share": 0.6},
                {"name": "Indexing", "share": 0.4}
            ],
            "question_types": ["MULTIPLE_CHOICE", "ESSAY"],
            "questions": [
                {
                    "summary": "Identify 3NF anomalies",
                    "topic": "Normalization",
                    "question_type": "MULTIPLE_CHOICE",
                    "difficulty": "basic"
                },
                {
                    "summary": "Compare B-Tree vs Hash indexing",
                    "topic": "Indexing",
                    "question_type": "ESSAY",
                    "difficulty": "advanced"
                }
            ],
            "format_notes": "Standard exam format"
        })

        with patch("pilot.app.backend.analysis.generate_text", return_value=llm_response):
            post_resp = self.client.post(f"/api/v1/documents/{doc_id}/analysis")
            self.assertEqual(post_resp.status_code, 201)
            payload = post_resp.json()
            blueprint_id = payload["blueprint_id"]
            self.assertEqual(payload["document_id"], doc_id)
            self.assertEqual(len(payload["blueprint"]["topics"]), 2)
            self.assertEqual(len(payload["blueprint"]["questions"]), 2)
            self.assertEqual(payload["blueprint"]["questions"][0]["difficulty"], "basic")
            self.assertEqual(payload["blueprint"]["questions"][1]["difficulty"], "advanced")

        # Verify in database table exam_blueprints
        session_factory = self.app.state.session_factory
        with session_factory() as session:
            bp = session.query(ExamBlueprint).filter_by(id=blueprint_id).first()
            self.assertIsNotNone(bp)
            self.assertEqual(bp.document_id, doc_id)
            stored_json = json.loads(bp.blueprint_json)
            self.assertEqual(stored_json["topics"][0]["name"], "Normalization")

        # Verify GET /api/v1/blueprints/{blueprint_id}
        get_resp = self.client.get(f"/api/v1/blueprints/{blueprint_id}")
        self.assertEqual(get_resp.status_code, 200)
        get_payload = get_resp.json()
        self.assertEqual(get_payload["blueprint_id"], blueprint_id)
        self.assertEqual(get_payload["document_id"], doc_id)
        self.assertEqual(get_payload["blueprint"]["topics"][1]["name"], "Indexing")

    def test_markdown_fenced_json_is_accepted(self):
        doc_id = self._create_test_document(status="PARSED")
        fenced_response = (
            "```json\n"
            "{\n"
            '  "topics": [{"name": "Sorting", "share": 1.0}],\n'
            '  "question_types": ["MULTIPLE_CHOICE"],\n'
            '  "questions": [{\n'
            '    "summary": "Merge sort recurrence",\n'
            '    "topic": "Sorting",\n'
            '    "question_type": "MULTIPLE_CHOICE",\n'
            '    "difficulty": "intermediate"\n'
            "  }],\n"
            '  "format_notes": "Single section"\n'
            "}\n"
            "```"
        )

        with patch("pilot.app.backend.analysis.generate_text", return_value=fenced_response):
            resp = self.client.post(f"/api/v1/documents/{doc_id}/analysis")
            self.assertEqual(resp.status_code, 201)
            payload = resp.json()
            self.assertEqual(payload["blueprint"]["questions"][0]["difficulty"], "intermediate")

    def test_invalid_json_gives_502_and_saves_nothing(self):
        doc_id = self._create_test_document(status="PARSED")
        broken_json = "This is not JSON at all."

        with patch("pilot.app.backend.analysis.generate_text", return_value=broken_json):
            resp = self.client.post(f"/api/v1/documents/{doc_id}/analysis")
            self.assertEqual(resp.status_code, 502)

        session_factory = self.app.state.session_factory
        with session_factory() as session:
            count = session.query(ExamBlueprint).filter_by(document_id=doc_id).count()
            self.assertEqual(count, 0)

    def test_empty_object_gives_502_and_saves_nothing(self):
        doc_id = self._create_test_document(status="PARSED")
        with patch("pilot.app.backend.analysis.generate_text", return_value="{}"):
            resp = self.client.post(f"/api/v1/documents/{doc_id}/analysis")
            self.assertEqual(resp.status_code, 502)

        session_factory = self.app.state.session_factory
        with session_factory() as session:
            count = session.query(ExamBlueprint).filter_by(document_id=doc_id).count()
            self.assertEqual(count, 0)

    def test_share_above_1_gives_502_and_saves_nothing(self):
        doc_id = self._create_test_document(status="PARSED")
        invalid_share_json = json.dumps({
            "topics": [{"name": "Sorting", "share": 1.5}],
            "question_types": ["MULTIPLE_CHOICE"],
            "questions": [{
                "summary": "Merge sort complexity",
                "topic": "Sorting",
                "question_type": "MULTIPLE_CHOICE",
                "difficulty": "basic"
            }],
            "format_notes": ""
        })
        with patch("pilot.app.backend.analysis.generate_text", return_value=invalid_share_json):
            resp = self.client.post(f"/api/v1/documents/{doc_id}/analysis")
            self.assertEqual(resp.status_code, 502)

        session_factory = self.app.state.session_factory
        with session_factory() as session:
            count = session.query(ExamBlueprint).filter_by(document_id=doc_id).count()
            self.assertEqual(count, 0)

    def test_shares_summing_to_0_7_give_502(self):
        doc_id = self._create_test_document(status="PARSED")
        bad_sum_json = json.dumps({
            "topics": [
                {"name": "Trees", "share": 0.4},
                {"name": "Graphs", "share": 0.3}
            ],
            "question_types": ["SHORT_ANSWER"],
            "questions": [{
                "summary": "DFS vs BFS",
                "topic": "Graphs",
                "question_type": "SHORT_ANSWER",
                "difficulty": "intermediate"
            }],
            "format_notes": ""
        })
        with patch("pilot.app.backend.analysis.generate_text", return_value=bad_sum_json):
            resp = self.client.post(f"/api/v1/documents/{doc_id}/analysis")
            self.assertEqual(resp.status_code, 502)

        session_factory = self.app.state.session_factory
        with session_factory() as session:
            count = session.query(ExamBlueprint).filter_by(document_id=doc_id).count()
            self.assertEqual(count, 0)

    def test_string_share_gives_502(self):
        doc_id = self._create_test_document(status="PARSED")
        string_share_json = json.dumps({
            "topics": [{"name": "Sorting", "share": "0.5"}],
            "question_types": ["MULTIPLE_CHOICE"],
            "questions": [{
                "summary": "Heap sort",
                "topic": "Sorting",
                "question_type": "MULTIPLE_CHOICE",
                "difficulty": "basic"
            }],
            "format_notes": ""
        })
        with patch("pilot.app.backend.analysis.generate_text", return_value=string_share_json):
            resp = self.client.post(f"/api/v1/documents/{doc_id}/analysis")
            self.assertEqual(resp.status_code, 502)

        session_factory = self.app.state.session_factory
        with session_factory() as session:
            count = session.query(ExamBlueprint).filter_by(document_id=doc_id).count()
            self.assertEqual(count, 0)

    def test_text_longer_than_20000_characters_is_cut_in_the_prompt(self):
        long_text = "A" * 25000
        doc_id = self._create_test_document(status="PARSED", parsed_text=long_text)
        valid_llm_json = json.dumps({
            "topics": [{"name": "Architecture", "share": 1.0}],
            "question_types": ["SHORT_ANSWER"],
            "questions": [{
                "summary": "Pipelining hazards",
                "topic": "Architecture",
                "question_type": "SHORT_ANSWER",
                "difficulty": "advanced"
            }],
            "format_notes": ""
        })

        with patch("pilot.app.backend.analysis.generate_text", return_value=valid_llm_json) as mock_gen:
            resp = self.client.post(f"/api/v1/documents/{doc_id}/analysis")
            self.assertEqual(resp.status_code, 201)
            sent_prompt = mock_gen.call_args[0][0]
            self.assertIn("[Note: Document content truncated at 20000 characters.]", sent_prompt)
            self.assertNotIn("A" * 20001, sent_prompt)

    def test_wrong_difficulty_value_gives_502_and_saves_nothing(self):
        doc_id = self._create_test_document(status="PARSED")
        wrong_difficulty_json = json.dumps({
            "topics": [{"name": "Math", "share": 1.0}],
            "question_types": ["OPEN"],
            "questions": [{
                "summary": "Solve integral",
                "topic": "Math",
                "question_type": "OPEN",
                "difficulty": "impossible_difficulty"
            }],
            "format_notes": ""
        })

        with patch("pilot.app.backend.analysis.generate_text", return_value=wrong_difficulty_json):
            resp = self.client.post(f"/api/v1/documents/{doc_id}/analysis")
            self.assertEqual(resp.status_code, 502)

        session_factory = self.app.state.session_factory
        with session_factory() as session:
            count = session.query(ExamBlueprint).filter_by(document_id=doc_id).count()
            self.assertEqual(count, 0)

    def test_llm_error_gives_502_and_never_leaks_key(self):
        doc_id = self._create_test_document(status="PARSED")
        with patch("pilot.app.backend.analysis.generate_text", side_effect=LLMConnectionError("Network timeout")):
            resp = self.client.post(f"/api/v1/documents/{doc_id}/analysis")
            self.assertEqual(resp.status_code, 502)
            self.assertNotIn("API_KEY", resp.text)

    def test_unknown_document_returns_404(self):
        resp = self.client.post("/api/v1/documents/non-existent-doc-id/analysis")
        self.assertEqual(resp.status_code, 404)

    def test_document_not_parsed_returns_409(self):
        doc_id = self._create_test_document(status="FAILED", parsed_text=None)
        resp = self.client.post(f"/api/v1/documents/{doc_id}/analysis")
        self.assertEqual(resp.status_code, 409)

    def test_unknown_blueprint_returns_404(self):
        resp = self.client.get("/api/v1/blueprints/non-existent-blueprint-id")
        self.assertEqual(resp.status_code, 404)

    def test_topic_matching_case_and_whitespace_accepted(self):
        doc_id = self._create_test_document(status="PARSED")
        valid_json = json.dumps({
            "topics": [{"name": "Sorting", "share": 1.0}],
            "question_types": ["MULTIPLE_CHOICE"],
            "questions": [{
                "summary": "Merge sort test",
                "topic": "sorting ",
                "question_type": "MULTIPLE_CHOICE",
                "difficulty": "basic"
            }],
            "format_notes": ""
        })
        with patch("pilot.app.backend.analysis.generate_text", return_value=valid_json):
            resp = self.client.post(f"/api/v1/documents/{doc_id}/analysis")
            self.assertEqual(resp.status_code, 201)
            payload = resp.json()
            self.assertEqual(payload["blueprint"]["questions"][0]["topic"], "sorting ")

    def test_really_different_topic_gives_502_and_saves_nothing(self):
        doc_id = self._create_test_document(status="PARSED")
        mismatched_json = json.dumps({
            "topics": [{"name": "Graphs", "share": 1.0}],
            "question_types": ["MULTIPLE_CHOICE"],
            "questions": [{
                "summary": "Sorting complexity",
                "topic": "Sorting Algorithms",
                "question_type": "MULTIPLE_CHOICE",
                "difficulty": "basic"
            }],
            "format_notes": ""
        })
        with patch("pilot.app.backend.analysis.generate_text", return_value=mismatched_json):
            resp = self.client.post(f"/api/v1/documents/{doc_id}/analysis")
            self.assertEqual(resp.status_code, 502)

        session_factory = self.app.state.session_factory
        with session_factory() as session:
            count = session.query(ExamBlueprint).filter_by(document_id=doc_id).count()
            self.assertEqual(count, 0)

    def test_shares_summing_to_0_9_accepted(self):
        doc_id = self._create_test_document(status="PARSED")
        shares_0_9_json = json.dumps({
            "topics": [
                {"name": "Algebra", "share": 0.6},
                {"name": "Geometry", "share": 0.3}
            ],
            "question_types": ["SHORT_ANSWER"],
            "questions": [
                {
                    "summary": "Solve quadratic",
                    "topic": "Algebra",
                    "question_type": "SHORT_ANSWER",
                    "difficulty": "intermediate"
                },
                {
                    "summary": "Calculate triangle area",
                    "topic": "Geometry",
                    "question_type": "SHORT_ANSWER",
                    "difficulty": "basic"
                }
            ],
            "format_notes": ""
        })
        with patch("pilot.app.backend.analysis.generate_text", return_value=shares_0_9_json):
            resp = self.client.post(f"/api/v1/documents/{doc_id}/analysis")
            self.assertEqual(resp.status_code, 201)
            payload = resp.json()
            self.assertEqual(len(payload["blueprint"]["topics"]), 2)


if __name__ == "__main__":
    unittest.main()
