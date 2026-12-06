import json
import re
from typing import Any, Dict, List, Literal
from pydantic import BaseModel, Field, StrictFloat, ValidationError, model_validator

from pilot.app.backend.llm_client import generate_text


class TopicDistribution(BaseModel):
    name: str = Field(..., min_length=1)
    share: StrictFloat = Field(..., ge=0.0, le=1.0)


class QuestionItem(BaseModel):
    summary: str = Field(..., min_length=1)
    topic: str = Field(..., min_length=1)
    question_type: str = Field(..., min_length=1)
    difficulty: Literal["basic", "intermediate", "advanced"]


class BlueprintAnalysis(BaseModel):
    topics: List[TopicDistribution] = Field(..., min_length=1)
    question_types: List[str] = Field(..., min_length=1)
    questions: List[QuestionItem] = Field(..., min_length=1)
    format_notes: str = Field(default="")

    @model_validator(mode="after")
    def validate_blueprint(self) -> "BlueprintAnalysis":
        total_share = sum(t.share for t in self.topics)
        # 1.0 +/- 0.1 with an extra 1e-9 float tolerance to ensure sums like 0.6 + 0.3 (0.9) are accepted
        if not ((0.90 - 1e-9) <= total_share <= (1.10 + 1e-9)):
            raise ValueError(f"Topic shares must sum to 1.0 within +/- 0.1. Current sum: {total_share:.4f}")

        normalized_topics = {t.name.strip().lower() for t in self.topics}
        for q in self.questions:
            if q.topic.strip().lower() not in normalized_topics:
                declared_names = sorted({t.name for t in self.topics})
                raise ValueError(f"Question topic '{q.topic}' is not in the declared topics list: {declared_names}")
        return self


class AnalysisError(Exception):
    """Raised when structural decomposition or parsing fails."""
    pass


def _strip_markdown_fences(content: str) -> str:
    cleaned = content.strip()
    match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, flags=re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return cleaned


MAX_DOC_CHARS = 20000


def analyze_document(text: str) -> Dict[str, Any]:
    if not text or not text.strip():
        raise AnalysisError("Document text is empty; cannot perform decomposition.")

    clean_text = text.strip()
    if len(clean_text) > MAX_DOC_CHARS:
        doc_snippet = clean_text[:MAX_DOC_CHARS] + "\n[Note: Document content truncated at 20000 characters.]"
    else:
        doc_snippet = clean_text

    prompt = (
        "You are an expert exam analyzer. Analyze the following parsed exam document text "
        "and identify its structural and pedagogical decomposition.\n"
        "Answer with JSON only.\n"
        "Required JSON structure:\n"
        "{\n"
        '  "topics": [{"name": string, "share": float}],\n'
        '  "question_types": [string],\n'
        '  "questions": [{"summary": string, "topic": string, "question_type": string, "difficulty": "basic" | "intermediate" | "advanced"}],\n'
        '  "format_notes": string\n'
        "}\n"
        "Rules:\n"
        "- topics, question_types, and questions must each contain at least one item.\n"
        "- topic share must be a float between 0.0 and 1.0, and the sum of shares must be approximately 1.0 (within +/- 0.1).\n"
        "- Include one entry in questions per question found in the text.\n"
        "- Each question's topic must be one of the listed topic names.\n\n"
        "Document content:\n"
        f"{doc_snippet}"
    )

    try:
        raw_response = generate_text(prompt)
    except Exception as exc:
        raise AnalysisError(f"LLM generation failed: {exc}") from exc

    cleaned = _strip_markdown_fences(raw_response)
    try:
        parsed_json = json.loads(cleaned)
    except Exception as exc:
        raise AnalysisError(f"Failed to parse LLM response as JSON: {exc}") from exc

    try:
        validated = BlueprintAnalysis.model_validate(parsed_json)
    except ValidationError as exc:
        raise AnalysisError(f"LLM response failed schema validation: {exc}") from exc

    return validated.model_dump()
