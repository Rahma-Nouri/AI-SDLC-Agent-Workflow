import io
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import pypdf


class DocumentParsingError(Exception):
    """Base exception raised when document extraction fails."""
    pass


class CorruptedDocumentError(DocumentParsingError):
    """Raised when the document file format is invalid, empty, or unreadable."""
    pass


class UnsupportedFormatError(DocumentParsingError):
    """Raised when the document format or extension is unsupported."""
    pass


@dataclass
class ExtractionResult:
    text: str
    page_count: int
    char_count: int
    metadata: Dict[str, str] = field(default_factory=dict)
    layout_detected: str = "single_column"
    warnings: List[str] = field(default_factory=list)


class DocumentParser:
    """
    Parser responsible for extracting text from academic documents (PDFs and plain text)
    using pypdf with column separation and structural checks.
    """

    def parse_file(self, file_path: Union[str, Path]) -> ExtractionResult:
        path = Path(file_path)
        if not path.exists():
            raise CorruptedDocumentError(f"File not found: {file_path}")
        if not path.is_file():
            raise CorruptedDocumentError(f"Path is not a regular file: {file_path}")
        if path.stat().st_size == 0:
            raise CorruptedDocumentError(f"Document file is empty (0 bytes): {file_path}")

        try:
            with open(path, "rb") as f:
                content = f.read()
        except Exception as e:
            raise CorruptedDocumentError(f"Failed to read file: {e}") from e

        return self.parse_bytes(content, filename_hint=path.name)

    def parse_text(self, text_content: str, filename_hint: Optional[str] = None) -> ExtractionResult:
        if text_content is None or len(text_content.strip()) == 0:
            raise CorruptedDocumentError("Text content is empty.")

        cleaned = self._clean_text(text_content)
        return ExtractionResult(
            text=cleaned,
            page_count=1,
            char_count=len(cleaned),
            layout_detected="plain_text"
        )

    def parse_bytes(self, data: bytes, filename_hint: Optional[str] = None) -> ExtractionResult:
        if not data or len(data) == 0:
            raise CorruptedDocumentError("Document content is empty.")

        filename = (filename_hint or "").lower()
        is_pdf = data.startswith(b"%PDF-") or filename.endswith(".pdf")

        if is_pdf:
            return self._parse_pdf(data)

        text_extensions = (".txt", ".text", ".md")
        has_text_ext = filename.endswith(text_extensions)

        if not has_text_ext:
            if b"\x00" in data[:1024]:
                raise UnsupportedFormatError(f"Binary or unsupported file format: {filename_hint or 'unknown'}")
            if filename and "." in filename and not has_text_ext:
                raise UnsupportedFormatError(f"Unsupported format for document: {filename_hint}")

        return self._parse_text_bytes(data)

    def _extract_page_column_separated(self, page: pypdf.PageObject) -> Tuple[str, bool]:
        text_elements: List[Tuple[float, float, str]] = []

        def visitor(text: str, cm, tm, font_dict, font_size):
            if text and text.strip():
                x = tm[4]
                y = tm[5]
                text_elements.append((x, y, text))

        try:
            page.extract_text(visitor_text=visitor)
        except Exception:
            return page.extract_text() or "", False

        if not text_elements:
            fallback = page.extract_text() or ""
            return fallback, False

        page_width = float(page.mediabox.width) if page.mediabox else 612.0
        midpoint = page_width / 2.0

        left_elements = [el for el in text_elements if el[0] < midpoint]
        right_elements = [el for el in text_elements if el[0] >= midpoint]

        is_multi_column = len(left_elements) >= 3 and len(right_elements) >= 3

        if not is_multi_column:
            lines_by_y: Dict[int, List[Tuple[float, str]]] = {}
            for x, y, t in text_elements:
                line_key = int(round(y / 4.0)) * 4
                lines_by_y.setdefault(line_key, []).append((x, t))

            sorted_y = sorted(lines_by_y.keys(), reverse=True)
            page_lines = []
            for y_k in sorted_y:
                row_items = sorted(lines_by_y[y_k], key=lambda item: item[0])
                page_lines.append(" ".join(t for _, t in row_items))
            return "\n".join(page_lines), False

        def build_column_text(elements: List[Tuple[float, float, str]]) -> str:
            lines_by_y: Dict[int, List[Tuple[float, str]]] = {}
            for x, y, t in elements:
                line_key = int(round(y / 4.0)) * 4
                lines_by_y.setdefault(line_key, []).append((x, t))
            sorted_y = sorted(lines_by_y.keys(), reverse=True)
            col_lines = []
            for y_k in sorted_y:
                row_items = sorted(lines_by_y[y_k], key=lambda item: item[0])
                col_lines.append(" ".join(t for _, t in row_items))
            return "\n".join(col_lines)

        left_text = build_column_text(left_elements)
        right_text = build_column_text(right_elements)
        combined_text = left_text + "\n\n" + right_text
        return combined_text, True

    def _parse_pdf(self, data: bytes, extraction_mode: str = "column_aware") -> ExtractionResult:
        if not data.startswith(b"%PDF-"):
            raise CorruptedDocumentError("Document does not have a valid PDF header (%PDF-).")

        stream = io.BytesIO(data)
        try:
            reader = pypdf.PdfReader(stream)
        except Exception as e:
            raise CorruptedDocumentError(f"pypdf failed to parse PDF document: {e}") from e

        if reader.is_encrypted:
            try:
                decrypted = reader.decrypt("")
                if not decrypted:
                    raise CorruptedDocumentError("PDF is encrypted and could not be unlocked with an empty password.")
            except Exception as e:
                raise CorruptedDocumentError(f"Failed to decrypt encrypted PDF: {e}") from e

        try:
            num_pages = len(reader.pages)
        except Exception as e:
            raise CorruptedDocumentError(f"Failed to inspect PDF pages: {e}") from e

        if num_pages == 0:
            raise CorruptedDocumentError("PDF contains no pages.")

        extracted_pages: List[str] = []
        warnings: List[str] = []
        multi_column_detected = False

        for page_idx, page in enumerate(reader.pages):
            page_text = ""
            try:
                if extraction_mode == "column_aware":
                    page_text, is_multi = self._extract_page_column_separated(page)
                    if is_multi:
                        multi_column_detected = True
                elif extraction_mode == "layout":
                    page_text = page.extract_text(extraction_mode="layout") or ""
                else:
                    page_text = page.extract_text(extraction_mode="plain") or ""
            except Exception as err:
                warnings.append(f"Page {page_idx + 1} extraction warning: {err}")
                page_text = ""

            cleaned_page = self._normalize_page_layout(page_text)
            if cleaned_page:
                extracted_pages.append(cleaned_page)

        full_text = "\n\n".join(extracted_pages).strip()
        if not full_text:
            raise CorruptedDocumentError("PDF contains no extractable text content.")

        if extraction_mode == "layout":
            multi_column_lines = 0
            for line in full_text.splitlines():
                stripped = line.strip()
                if len(stripped) > 20 and "    " in stripped:
                    multi_column_lines += 1
            detected_layout = "multi_column" if multi_column_lines >= 3 else "single_column"
        elif extraction_mode == "column_aware":
            detected_layout = "multi_column" if multi_column_detected else "single_column"
        else:
            detected_layout = "single_column"

        metadata: Dict[str, str] = {}
        if reader.metadata:
            for k, v in reader.metadata.items():
                if isinstance(v, str):
                    clean_key = str(k).lstrip("/")
                    metadata[clean_key] = v

        return ExtractionResult(
            text=full_text,
            page_count=num_pages,
            char_count=len(full_text),
            metadata=metadata,
            layout_detected=detected_layout,
            warnings=warnings
        )

    def _parse_text_bytes(self, data: bytes) -> ExtractionResult:
        for encoding in ("utf-8", "utf-8-sig", "latin-1", "cp1252"):
            try:
                text = data.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise CorruptedDocumentError("Text document encoding could not be determined.")

        cleaned = self._clean_text(text)
        if not cleaned:
            raise CorruptedDocumentError("Document contains only whitespace or unprintable characters.")

        return ExtractionResult(
            text=cleaned,
            page_count=1,
            char_count=len(cleaned),
            layout_detected="plain_text"
        )

    def _normalize_page_layout(self, text: str) -> str:
        if not text:
            return ""
        lines = [line.rstrip() for line in text.splitlines()]
        normalized: List[str] = []
        consecutive_empty = 0
        for line in lines:
            if not line.strip():
                consecutive_empty += 1
                if consecutive_empty <= 1:
                    normalized.append("")
            else:
                consecutive_empty = 0
                normalized.append(line)
        return "\n".join(normalized)

    def _clean_text(self, text: str) -> str:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        return text.strip()


def benchmark_extraction(sample_documents: Dict[str, bytes]) -> Dict[str, Dict[str, Any]]:
    """
    Benchmarks parser throughput and extraction differences across modes:
    - column_aware
    - layout
    - plain
    """
    parser = DocumentParser()
    benchmark_results: Dict[str, Dict[str, Any]] = {}

    for doc_name, content in sample_documents.items():
        doc_bench: Dict[str, Any] = {}
        is_pdf = content.startswith(b"%PDF-") or doc_name.lower().endswith(".pdf")

        modes = ["column_aware", "layout", "plain"] if is_pdf else ["default"]
        for mode in modes:
            start_time = time.perf_counter()
            if is_pdf:
                result = parser._parse_pdf(content, extraction_mode=mode)
            else:
                result = parser.parse_bytes(content, filename_hint=doc_name)
            duration = time.perf_counter() - start_time

            doc_bench[mode] = {
                "duration_seconds": round(duration, 5),
                "char_count": result.char_count,
                "page_count": result.page_count,
                "layout": result.layout_detected,
                "chars_per_sec": round(result.char_count / max(duration, 0.00001), 2),
                "line_count": len(result.text.splitlines())
            }

        benchmark_results[doc_name] = doc_bench

    return benchmark_results
