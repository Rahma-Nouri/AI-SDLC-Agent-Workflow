import io
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from pilot.app.backend.main import DEMO_USER_EMAIL, create_app
from pilot.app.backend.models import Document, User


def make_sample_pdf_bytes(text: str = "Sample Midterm Exam Question 1") -> bytes:
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    c.setFont("Helvetica", 12)
    c.drawString(72, 720, text)
    c.showPage()
    c.save()
    return buffer.getvalue()


class TestDocumentIngestionPipeline(unittest.TestCase):
    def setUp(self):
        self.original_pilot_data_dir = os.environ.get("PILOT_DATA_DIR")
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.db_path = self.temp_path / "test_ingestion.db"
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

    def test_upload_pdf_exam_file_and_verify_persistence_and_detail(self):
        pdf_bytes = make_sample_pdf_bytes("What is the time complexity of binary search?")
        files = {"file": ("past_exam_2023.pdf", pdf_bytes, "application/pdf")}
        data = {"doc_type": "EXAM_SAMPLE", "title": "Past Exam 2023"}

        response = self.client.post("/api/v1/documents", data=data, files=files)
        self.assertEqual(response.status_code, 202)
        payload = response.json()
        self.assertIn("document_id", payload)
        doc_id = payload["document_id"]
        self.assertEqual(payload["status"], "PARSED")

        # Verify database persistence with student association
        session_factory = self.app.state.session_factory
        with session_factory() as session:
            doc = session.query(Document).filter_by(id=doc_id).first()
            self.assertIsNotNone(doc)
            self.assertEqual(doc.title, "Past Exam 2023")
            self.assertEqual(doc.doc_type, "EXAM_SAMPLE")
            self.assertEqual(doc.status, "PARSED")
            self.assertIn("binary search", doc.parsed_text)
            self.assertTrue(Path(doc.storage_path).exists())

            user = session.query(User).filter_by(id=doc.user_id).first()
            self.assertIsNotNone(user)
            self.assertEqual(user.email, DEMO_USER_EMAIL)

        # Verify GET /api/v1/documents/{document_id} returns PARSED status matching POST
        get_resp = self.client.get(f"/api/v1/documents/{doc_id}")
        self.assertEqual(get_resp.status_code, 200)
        get_data = get_resp.json()
        self.assertEqual(get_data["document_id"], doc_id)
        self.assertEqual(get_data["title"], "Past Exam 2023")
        self.assertEqual(get_data["doc_type"], "EXAM_SAMPLE")
        self.assertEqual(get_data["status"], "PARSED")
        self.assertGreater(get_data["extracted_char_count"], 0)
        self.assertIn("created_at", get_data)

    def test_upload_raw_question_list_text_file(self):
        raw_questions = (
            "1. Explain ACID properties in DBMS.\n"
            "2. Compare B-Trees and Hash Indexing.\n"
            "3. Write an SQL query using GROUP BY and HAVING."
        )
        files = {"file": ("questions_list.txt", raw_questions.encode("utf-8"), "text/plain")}
        data = {"doc_type": "EXAM_SAMPLE", "title": "Database Questions List"}

        response = self.client.post("/api/v1/documents", data=data, files=files)
        self.assertEqual(response.status_code, 202)
        doc_id = response.json()["document_id"]

        session_factory = self.app.state.session_factory
        with session_factory() as session:
            doc = session.query(Document).filter_by(id=doc_id).first()
            self.assertIsNotNone(doc)
            self.assertEqual(doc.status, "PARSED")
            self.assertIn("ACID properties", doc.parsed_text)
            self.assertIn("Hash Indexing", doc.parsed_text)

        get_resp = self.client.get(f"/api/v1/documents/{doc_id}")
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(get_resp.json()["status"], "PARSED")
        self.assertEqual(get_resp.json()["extracted_char_count"], len(raw_questions.strip()))

    def test_upload_path_traversal_filename_stores_safely_inside_uploads(self):
        content = b"Safe content with malicious path attempt"
        files = {"file": ("../../evil.txt", content, "text/plain")}
        data = {"doc_type": "EXAM_SAMPLE", "title": "Traversal Test"}

        response = self.client.post("/api/v1/documents", data=data, files=files)
        self.assertEqual(response.status_code, 202)
        doc_id = response.json()["document_id"]

        session_factory = self.app.state.session_factory
        with session_factory() as session:
            doc = session.query(Document).filter_by(id=doc_id).first()
            self.assertIsNotNone(doc)
            stored_path = Path(doc.storage_path).resolve()
            uploads_dir = (self.temp_path / "uploads").resolve()

            # Must be inside uploads directory
            self.assertTrue(stored_path.is_relative_to(uploads_dir))
            # Stored filename must start with doc_id prefix and have only base name 'evil.txt'
            self.assertEqual(stored_path.name, f"{doc_id}_evil.txt")
            self.assertTrue(stored_path.exists())

    def test_upload_broken_pdf_returns_202_and_failed_status_with_db_row(self):
        broken_pdf_bytes = b"%PDF-1.4\nCORRUPTED_NOT_REAL_PDF_STREAM\n%%EOF"
        files = {"file": ("broken_exam.pdf", broken_pdf_bytes, "application/pdf")}
        data = {"doc_type": "EXAM_SAMPLE", "title": "Broken Exam"}

        response = self.client.post("/api/v1/documents", data=data, files=files)
        self.assertEqual(response.status_code, 202)
        payload = response.json()
        doc_id = payload["document_id"]
        self.assertEqual(payload["status"], "FAILED")
        self.assertIn("Extraction failed", payload["message"])

        session_factory = self.app.state.session_factory
        with session_factory() as session:
            doc = session.query(Document).filter_by(id=doc_id).first()
            self.assertIsNotNone(doc)
            self.assertEqual(doc.status, "FAILED")
            self.assertIsNone(doc.parsed_text)
            self.assertTrue(Path(doc.storage_path).exists())

        get_resp = self.client.get(f"/api/v1/documents/{doc_id}")
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(get_resp.json()["status"], "FAILED")
        self.assertEqual(get_resp.json()["extracted_char_count"], 0)

    def test_upload_unsupported_format_returns_415_and_persists_failed_row(self):
        binary_junk = b"\x00\x01\x02\x03NOT_A_PDF_OR_TEXT"
        files = {"file": ("unsupported.bin", binary_junk, "application/octet-stream")}
        data = {"doc_type": "EXAM_SAMPLE", "title": "Invalid File"}

        response = self.client.post("/api/v1/documents", data=data, files=files)
        self.assertEqual(response.status_code, 415)

        session_factory = self.app.state.session_factory
        with session_factory() as session:
            doc = session.query(Document).filter_by(title="Invalid File").first()
            self.assertIsNotNone(doc)
            self.assertEqual(doc.status, "FAILED")
            self.assertIsNone(doc.parsed_text)
            self.assertTrue(Path(doc.storage_path).exists())

    def test_get_nonexistent_document_returns_404(self):
        response = self.client.get("/api/v1/documents/nonexistent-id-0000")
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
