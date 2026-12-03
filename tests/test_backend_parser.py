import io
import os
import tempfile
import unittest
from pathlib import Path

from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from pilot.app.backend.parser import (
    DocumentParser,
    CorruptedDocumentError,
    ExtractionResult,
    benchmark_extraction
)


def generate_two_column_pdf_bytes() -> bytes:
    """
    Generates a genuine two-column PDF in memory using ReportLab.
    Left column: Section A questions.
    Right column: Section B questions.
    """
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)

    # Left column at x = 50
    c.setFont("Helvetica-Bold", 12)
    c.drawString(50, 750, "Section A: Algorithms")
    c.setFont("Helvetica", 10)
    c.drawString(50, 730, "Question 1: What is Quicksort complexity in best case?")
    c.drawString(50, 710, "Option A: O(n log n)")
    c.drawString(50, 690, "Option B: O(n^2)")
    c.drawString(50, 670, "Question 2: Define dynamic programming memoization.")

    # Right column at x = 320
    c.setFont("Helvetica-Bold", 12)
    c.drawString(320, 750, "Section B: Systems Architecture")
    c.setFont("Helvetica", 10)
    c.drawString(320, 730, "Question 3: Describe cache line replacement.")
    c.drawString(320, 710, "Option A: LRU Policy")
    c.drawString(320, 690, "Option B: Random Drop")
    c.drawString(320, 670, "Question 4: What is virtual memory address translation?")

    c.showPage()
    c.save()
    return buffer.getvalue()


def generate_single_column_pdf_bytes() -> bytes:
    """
    Generates a single column structured exam PDF in memory.
    """
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    c.setFont("Helvetica-Bold", 14)
    c.drawString(72, 750, "Midterm Examination: CS101")
    c.setFont("Helvetica", 11)
    c.drawString(72, 720, "1. Explain the difference between process and thread.")
    c.drawString(72, 690, "2. Detail the states of process lifecycle in modern OS.")
    c.showPage()
    c.save()
    return buffer.getvalue()


class TestDocumentParserPypdf(unittest.TestCase):
    def setUp(self):
        self.parser = DocumentParser()

    def test_parse_text_direct(self):
        text_data = "Midterm Exam\nQuestion 1: Define Big O notation."
        result = self.parser.parse_text(text_data)
        self.assertIsInstance(result, ExtractionResult)
        self.assertIn("Midterm Exam", result.text)
        self.assertIn("Question 1: Define Big O notation.", result.text)
        self.assertEqual(result.layout_detected, "plain_text")
        self.assertEqual(result.page_count, 1)

    def test_parse_file_path(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            pdf_path = Path(tmp_dir) / "exam_sheet.pdf"
            pdf_bytes = generate_single_column_pdf_bytes()
            pdf_path.write_bytes(pdf_bytes)

            result = self.parser.parse_file(pdf_path)
            self.assertIn("Midterm Examination: CS101", result.text)
            self.assertIn("Explain the difference between process and thread.", result.text)
            self.assertEqual(result.page_count, 1)

    def test_multi_column_pdf_extraction_extracts_both_columns(self):
        two_col_pdf = generate_two_column_pdf_bytes()
        result = self.parser.parse_bytes(two_col_pdf, filename_hint="two_column_exam.pdf")

        # Verify content from left column
        self.assertIn("Section A: Algorithms", result.text)
        self.assertIn("Question 1: What is Quicksort complexity", result.text)
        self.assertIn("Option A: O(n log n)", result.text)
        self.assertIn("Question 2: Define dynamic programming", result.text)

        # Verify content from right column
        self.assertIn("Section B: Systems Architecture", result.text)
        self.assertIn("Question 3: Describe cache line replacement", result.text)
        self.assertIn("Option A: LRU Policy", result.text)
        self.assertIn("Question 4: What is virtual memory address translation?", result.text)

    def test_corrupted_empty_bytes_raises_gracefully(self):
        with self.assertRaises(CorruptedDocumentError):
            self.parser.parse_bytes(b"", filename_hint="empty.pdf")

    def test_corrupted_pdf_data_raises_gracefully(self):
        corrupted_bytes = b"%PDF-1.4\nGARBAGE_PAYLOAD_NOT_REAL_PDF_DATA\n%%EOF"
        with self.assertRaises(CorruptedDocumentError):
            self.parser.parse_bytes(corrupted_bytes, filename_hint="broken.pdf")

    def test_nonexistent_file_raises_gracefully(self):
        with self.assertRaises(CorruptedDocumentError):
            self.parser.parse_file("/path/to/definitely_nonexistent_exam_file.pdf")

    def test_benchmark_extraction_measures_throughput(self):
        docs = {
            "single_column.pdf": generate_single_column_pdf_bytes(),
            "multi_column.pdf": generate_two_column_pdf_bytes(),
        }
        benchmarks = benchmark_extraction(docs)
        self.assertIn("single_column.pdf", benchmarks)
        self.assertIn("multi_column.pdf", benchmarks)
        for doc_key in benchmarks:
            entry = benchmarks[doc_key]
            self.assertGreater(entry["char_count"], 0)
            self.assertGreater(entry["page_count"], 0)
            self.assertGreaterEqual(entry["duration_seconds"], 0.0)
            self.assertGreater(entry["chars_per_sec"], 0)


if __name__ == "__main__":
    unittest.main()
