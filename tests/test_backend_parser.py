import io
import tempfile
import unittest
from pathlib import Path

from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from pilot.app.backend.parser import (
    DocumentParser,
    CorruptedDocumentError,
    UnsupportedFormatError,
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

    def test_multi_column_pdf_extraction_and_reading_order(self):
        two_col_pdf = generate_two_column_pdf_bytes()
        result = self.parser.parse_bytes(two_col_pdf, filename_hint="two_column_exam.pdf")

        # Assert multi-column layout is detected
        self.assertEqual(result.layout_detected, "multi_column")

        # Assert reading order within each column
        pos_q1 = result.text.find("Question 1: What is Quicksort complexity")
        pos_q2 = result.text.find("Question 2: Define dynamic programming")
        pos_q3 = result.text.find("Question 3: Describe cache line replacement")
        pos_q4 = result.text.find("Question 4: What is virtual memory address translation?")

        self.assertNotEqual(pos_q1, -1)
        self.assertNotEqual(pos_q2, -1)
        self.assertNotEqual(pos_q3, -1)
        self.assertNotEqual(pos_q4, -1)

        # Question 1 before Question 2, Question 3 before Question 4
        self.assertLess(pos_q1, pos_q2)
        self.assertLess(pos_q3, pos_q4)

        # Assert layout mode keeps columns distinct with whitespace separation
        # and no line combines question headers into a single corrupted line
        for line in result.text.splitlines():
            self.assertFalse(
                "Question 1" in line and "Question 3" in line and "    " not in line,
                "Columns merged together without separation."
            )

    def test_unsupported_binary_format_raises_gracefully(self):
        binary_payload = b"\x00\x01\x02\x03\x04\x05BINARY_IMAGE_DATA"
        with self.assertRaises(UnsupportedFormatError):
            self.parser.parse_bytes(binary_payload, filename_hint="photo.png")

        with self.assertRaises(UnsupportedFormatError):
            self.parser.parse_bytes(binary_payload, filename_hint="archive.zip")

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

    def test_benchmark_extraction_compares_modes_and_measures_quality(self):
        docs = {
            "single_column.pdf": generate_single_column_pdf_bytes(),
            "multi_column.pdf": generate_two_column_pdf_bytes(),
        }
        benchmarks = benchmark_extraction(docs)
        self.assertIn("single_column.pdf", benchmarks)
        self.assertIn("multi_column.pdf", benchmarks)

        two_col_bench = benchmarks["multi_column.pdf"]
        self.assertIn("layout", two_col_bench)
        self.assertIn("plain", two_col_bench)

        layout_mode = two_col_bench["layout"]
        plain_mode = two_col_bench["plain"]

        self.assertGreater(layout_mode["char_count"], 0)
        self.assertGreater(plain_mode["char_count"], 0)
        self.assertGreaterEqual(layout_mode["duration_seconds"], 0.0)
        self.assertGreaterEqual(plain_mode["duration_seconds"], 0.0)

        # Layout mode preserves column gaps as whitespace, yielding more spacing
        self.assertGreaterEqual(layout_mode["multi_column_separated_lines"], 3)


if __name__ == "__main__":
    unittest.main()
