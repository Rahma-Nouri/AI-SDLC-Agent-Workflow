import difflib
import json
import re
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, ValidationError, model_validator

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
            cleaned_options = [opt.strip() for opt in self.options]
            if len(set(cleaned_options)) != 4:
                raise ValueError("MULTIPLE_CHOICE options must all be distinct.")
            if not self.correct_option or not str(self.correct_option).strip():
                raise ValueError("MULTIPLE_CHOICE questions must specify a non-empty correct_option.")

            stripped_correct = str(self.correct_option).strip()
            # Allow letter mapping: A -> index 0, B -> index 1, C -> index 2, D -> index 3
            letter_map = {"A": 0, "B": 1, "C": 2, "D": 3}
            upper_key = stripped_correct.upper()
            if upper_key in letter_map and len(stripped_correct) == 1:
                self.correct_option = self.options[letter_map[upper_key]]
            else:
                matching_idx = None
                for idx, opt in enumerate(self.options):
                    if opt.strip().lower() == stripped_correct.lower():
                        matching_idx = idx
                        break
                if matching_idx is not None:
                    self.correct_option = self.options[matching_idx]
                else:
                    raise ValueError(f"correct_option '{self.correct_option}' must match one of the options or letter A-D.")
        elif self.question_type == "SHORT_ANSWER":
            self.options = None
            self.correct_option = None
            if not self.model_answer or not str(self.model_answer).strip():
                raise ValueError("SHORT_ANSWER questions must include a non-empty model_answer.")
        return self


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
    Calls generate_text requesting novel exam questions matching the blueprint,
    validates items independently, checks topic membership, and filters duplicates.
    Returns a dict with:
      - accepted_questions: List[GeneratedQuestionItem]
      - dropped_duplicates: int
      - dropped_invalid: int
    """
    blueprint_topics = blueprint.get("topics", [])
    valid_topic_names = {t.get("name", "").strip().lower() for t in blueprint_topics if isinstance(t, dict)}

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
        "- Generate 5 questions (output must contain between 3 and 8 questions).\n"
        "- Mirror the blueprint topic shares, question formats, and difficulty levels.\n"
        "- For MULTIPLE_CHOICE: options must contain exactly 4 distinct choices, and correct_option must be the exact text of one option or letter A-D.\n"
        "- For SHORT_ANSWER: options and correct_option must be null, and model_answer must be provided.\n"
        "- Points must be an integer (ge 1).\n"
        "- Topic must match one of the topics declared in the blueprint.\n"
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

    if not isinstance(parsed_json, dict) or "questions" not in parsed_json or not isinstance(parsed_json["questions"], list):
        raise GenerationError("Invalid JSON payload structure: missing questions list.")

    raw_question_list = parsed_json["questions"]
    if not (3 <= len(raw_question_list) <= 8):
        raise GenerationError(f"Expected between 3 and 8 questions, received {len(raw_question_list)}.")

    accepted_questions: List[GeneratedQuestionItem] = []
    dropped_duplicates = 0
    dropped_invalid = 0

    for raw_q in raw_question_list:
        try:
            validated_item = GeneratedQuestionItem.model_validate(raw_q)
        except (ValidationError, Exception):
            dropped_invalid += 1
            continue

        if valid_topic_names and validated_item.topic.strip().lower() not in valid_topic_names:
            dropped_invalid += 1
            continue

        if is_verbatim_duplicate(validated_item.prompt, source_text, threshold=0.8):
            dropped_duplicates += 1
        else:
            accepted_questions.append(validated_item)

    return {
        "accepted_questions": accepted_questions,
        "dropped_duplicates": dropped_duplicates,
        "dropped_invalid": dropped_invalid,
    }
