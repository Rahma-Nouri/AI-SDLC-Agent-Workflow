import difflib
import json
import re
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, model_validator

from pilot.app.backend.llm_client import generate_text


class GeneratedQuestionItem(BaseModel):
    question_type: Literal["MULTIPLE_CHOICE", "SHORT_ANSWER"]
    prompt: str = Field(..., min_length=1)
    options: Optional[List[str]] = None
    correct_option: Optional[str] = None
    model_answer: Optional[str] = None
    difficulty: Literal["basic", "intermediate", "advanced"]
    topic: str = Field(..., min_length=1)
    points: int = Field(default=10, ge=1)

    @model_validator(mode="after")
    def validate_question_shape(self) -> "GeneratedQuestionItem":
        if self.question_type == "MULTIPLE_CHOICE":
            if not self.options or len(self.options) != 4:
                raise ValueError("MULTIPLE_CHOICE questions must have exactly 4 options.")
            if not self.correct_option or not self.correct_option.strip():
                raise ValueError("MULTIPLE_CHOICE questions must specify a non-empty correct_option.")
            stripped_correct = self.correct_option.strip()
            normalized_options = [opt.strip() for opt in self.options]
            if stripped_correct not in normalized_options:
                raise ValueError(f"correct_option '{self.correct_option}' must match one of the options.")
        elif self.question_type == "SHORT_ANSWER":
            if not self.model_answer or not self.model_answer.strip():
                raise ValueError("SHORT_ANSWER questions must include a non-empty model_answer.")
        return self


class ExamGenerationPayload(BaseModel):
    questions: List[GeneratedQuestionItem] = Field(..., min_length=5, max_length=5)


class GenerationError(Exception):
    """Raised when exam question generation fails."""
    pass


def _strip_markdown_fences(content: str) -> str:
    cleaned = content.strip()
    match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, flags=re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return cleaned


def is_verbatim_duplicate(prompt: str, source_text: str, threshold: float = 0.8) -> bool:
    """
    Check if prompt has a SequenceMatcher similarity ratio >= threshold
    against any line or sentence in source_text.
    """
    if not prompt or not source_text:
        return False

    norm_prompt = " ".join(prompt.strip().lower().split())
    lines = source_text.splitlines()
    sentences = re.split(r"[.!?]+", source_text)
    candidates = lines + sentences

    matcher = difflib.SequenceMatcher(None, norm_prompt, "")
    for candidate in candidates:
        norm_candidate = " ".join(candidate.strip().lower().split())
        if len(norm_candidate) < 10:
            continue
        matcher.set_seq2(norm_candidate)
        if matcher.ratio() >= threshold:
            return True
    return False


def generate_exam_questions(
    blueprint: Dict[str, Any],
    source_text: str,
) -> Dict[str, Any]:
    """
    Calls generate_text asking for exactly 5 new questions matching the blueprint,
    validates response, and filters duplicates using difflib.
    Returns a dict with:
      - accepted_questions: List[GeneratedQuestionItem]
      - dropped_duplicates: int
    """
    topics = blueprint.get("topics", [])
    question_types = blueprint.get("question_types", ["MULTIPLE_CHOICE", "SHORT_ANSWER"])

    prompt = (
        "You are an expert exam question author. Generate exactly 5 novel practice exam questions "
        "grounded in the following source text and matching the specified blueprint topics and distribution.\n"
        "Respond with JSON only.\n"
        "Required JSON structure:\n"
        "{\n"
        '  "questions": [\n'
        '    {\n'
        '      "question_type": "MULTIPLE_CHOICE" | "SHORT_ANSWER",\n'
        '      "prompt": string,\n'
        '      "options": [string, string, string, string] | null,\n'
        '      "correct_option": string | null,\n'
        '      "model_answer": string | null,\n'
        '      "difficulty": "basic" | "intermediate" | "advanced",\n'
        '      "topic": string,\n'
        '      "points": 10\n'
        '    }\n'
        '  ]\n'
        "}\n"
        "Rules:\n"
        "- Exactly 5 questions must be returned.\n"
        "- Mirror the blueprint topic shares, question formats, and difficulty levels.\n"
        "- For MULTIPLE_CHOICE: options must contain exactly 4 distinct choices, and correct_option must match one of the choices.\n"
        "- For SHORT_ANSWER: options and correct_option should be null, and model_answer must be provided.\n"
        "- Do NOT copy questions verbatim from the source document text; formulate original questions.\n\n"
        f"Blueprint taxonomy:\n{json.dumps(blueprint, indent=2)}\n\n"
        f"Source document text:\n{source_text[:15000]}"
    )

    try:
        raw_response = generate_text(prompt)
    except Exception as exc:
        raise GenerationError(f"LLM invocation failed: {exc}") from exc

    cleaned = _strip_markdown_fences(raw_response)
    try:
        parsed_json = json.loads(cleaned)
    except Exception as exc:
        raise GenerationError(f"Failed to parse LLM response as JSON: {exc}") from exc

    try:
        validated = ExamGenerationPayload.model_validate(parsed_json)
    except Exception as exc:
        raise GenerationError(f"Generated questions failed schema validation: {exc}") from exc

    accepted_questions: List[GeneratedQuestionItem] = []
    dropped_duplicates = 0

    for q in validated.questions:
        if is_verbatim_duplicate(q.prompt, source_text, threshold=0.8):
            dropped_duplicates += 1
        else:
            accepted_questions.append(q)

    return {
        "accepted_questions": accepted_questions,
        "dropped_duplicates": dropped_duplicates,
    }
