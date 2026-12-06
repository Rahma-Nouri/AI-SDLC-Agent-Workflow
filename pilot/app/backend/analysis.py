import json
import re
from typing import Any, Dict, List, Literal
from pydantic import BaseModel, Field, ValidationError

from pilot.app.backend.llm_client import generate_text


class TopicDistribution(BaseModel):
    name: str = Field(..., min_length=1)
    share: float = Field(..., ge=0.0, le=1.0)


class QuestionItem(BaseModel):
    summary: str = Field(..., min_length=1)
    topic: str = Field(..., min_length=1)
    question_type: str = Field(..., min_length=1)
    difficulty: Literal["basic", "intermediate", "advanced"]


class BlueprintAnalysis(BaseModel):
    topics: List[TopicDistribution] = Field(default_factory=list)
    question_types: List[str] = Field(default_factory=list)
    questions: List[QuestionItem] = Field(default_factory=list)
    format_notes: str = Field(default="")


class AnalysisError(Exception):
    """Raised when structural decomposition or parsing fails."""
    pass


def _strip_markdown_fences(content: str) -> str:
    cleaned = content.strip()
    match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, flags=re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return cleaned


def analyze_document(text: str) -> Dict[str, Any]:
    if not text or not text.strip():
        raise AnalysisError("Document text is empty; cannot perform decomposition.")

    prompt = (
        "You are an expert exam analyzer. Analyze the following parsed exam document text "
        "and identify its structural and pedagogical decomposition.\n"
        "Respond with JSON ONLY (no commentary, no markdown fences unless standard json block).\n"
        "Required JSON structure:\n"
        "{\n"
        '  "topics": [{"name": string, "share": float (0.0 to 1.0, shares sum to approximately 1.0)}],\n'
        '  "question_types": [string],\n'
        '  "questions": [{"summary": string, "topic": string, "question_type": string, "difficulty": "basic" | "intermediate" | "advanced"}],\n'
        '  "format_notes": string\n'
        "}\n\n"
        "Document content:\n"
        f"{text.strip()}"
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
