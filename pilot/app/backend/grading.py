import json
import re
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field, ValidationError

from pilot.app.backend.llm_client import generate_text


class SubjectiveQuestionEvaluation(BaseModel):
    question_id: str = Field(..., min_length=1)
    score: int = Field(..., ge=0)
    feedback: str = Field(..., min_length=1)
    comparison_to_model_answer: str = Field(..., min_length=1)


class SubjectiveBatchEvaluationResponse(BaseModel):
    evaluations: List[SubjectiveQuestionEvaluation] = Field(default_factory=list)


def _strip_markdown_fences(content: str) -> str:
    cleaned = content.strip()
    match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, flags=re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return cleaned


def evaluate_objective_answer(student_answer: Optional[str], correct_option: Optional[str], max_points: int) -> Dict[str, Any]:
    norm_student = (student_answer or "").strip().lower()
    norm_correct = (correct_option or "").strip().lower()
    is_correct = bool(norm_student and norm_student == norm_correct)
    score = max_points if is_correct else 0
    feedback = (
        f"Correct. Your answer matches the expected option: {correct_option}."
        if is_correct
        else f"Incorrect. The expected answer was: {correct_option}."
    )
    return {
        "score": score,
        "is_correct": is_correct,
        "feedback": feedback,
        "correct_option": correct_option,
    }


def evaluate_subjective_answers_batch(items_to_grade: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """
    Evaluates short answer responses in exactly ONE batch LLM call.
    Expects items_to_grade with: question_id, prompt, model_answer, points, student_answer.
    Returns a dict mapping question_id to {
        'score': int,
        'feedback': str,
        'comparison_to_model_answer': str,
        'ai_feedback_unavailable': bool
    }
    """
    if not items_to_grade:
        return {}

    prompt_payload = []
    for item in items_to_grade:
        prompt_payload.append({
            "question_id": item["question_id"],
            "prompt": item["prompt"],
            "model_answer": item["model_answer"],
            "max_points": item["points"],
            "student_answer": item["student_answer"],
        })

    prompt = (
        "You are an expert academic evaluator. Evaluate the student answers for the following short answer questions "
        "strictly according to the model answer and point scale.\n"
        "Respond with JSON only.\n"
        "Required JSON structure:\n"
        "{\n"
        '  "evaluations": [\n'
        '    {\n'
        '      "question_id": string,\n'
        '      "score": integer (between 0 and max_points inclusive),\n'
        '      "feedback": string (2-3 constructive formative sentences),\n'
        '      "comparison_to_model_answer": string (detailed comparison against model_answer)\n'
        '    }\n'
        '  ]\n'
        "}\n"
        "Rules:\n"
        "- Output one evaluation object per question supplied in the list.\n"
        "- Do not award more than max_points or less than 0.\n"
        "- Ensure score is strictly an integer.\n\n"
        f"Questions to evaluate:\n{json.dumps(prompt_payload, indent=2)}"
    )

    raw_response = generate_text(prompt)
    cleaned = _strip_markdown_fences(raw_response)
    parsed_json = json.loads(cleaned)
    validated = SubjectiveBatchEvaluationResponse.model_validate(parsed_json)

    input_by_id = {item["question_id"]: item for item in items_to_grade}
    results: Dict[str, Dict[str, Any]] = {}

    # Validate that all required questions were evaluated
    evaluated_ids = {eval_item.question_id for eval_item in validated.evaluations}
    if not set(input_by_id.keys()).issubset(evaluated_ids):
        raise ValueError("Batch evaluation missing answers for one or more questions.")

    for eval_item in validated.evaluations:
        if eval_item.question_id not in input_by_id:
            continue
        max_p = input_by_id[eval_item.question_id]["points"]
        if not (0 <= eval_item.score <= max_p):
            raise ValueError(f"Score {eval_item.score} out of bounds [0, {max_p}] for question {eval_item.question_id}")
        results[eval_item.question_id] = {
            "score": eval_item.score,
            "feedback": eval_item.feedback,
            "comparison_to_model_answer": eval_item.comparison_to_model_answer,
            "ai_feedback_unavailable": False,
        }

    return results


def build_evaluation_report(questions: List[Any], student_answers_map: Dict[str, str]) -> Dict[str, Any]:
    """
    Grades an exam submission.
    Objective items graded deterministically (no LLM).
    Subjective items graded via single LLM batch call (or fallback if LLM/JSON fails).
    """
    total_score = 0
    max_score = 0
    evaluations_list = []

    subjective_to_grade: List[Dict[str, Any]] = []
    subjective_empty: Dict[str, Dict[str, Any]] = {}

    for q in questions:
        max_points = int(q.points or 10)
        max_score += max_points
        ans = (student_answers_map.get(q.question_id) or "").strip()

        if q.question_type == "MULTIPLE_CHOICE":
            obj_res = evaluate_objective_answer(ans, q.correct_option, max_points)
            total_score += obj_res["score"]
            evaluations_list.append({
                "question_id": q.question_id,
                "question_type": q.question_type,
                "score": obj_res["score"],
                "max_points": max_points,
                "correct": obj_res["is_correct"],
                "correct_option": q.correct_option,
                "feedback": obj_res["feedback"],
                "comparison_to_model_answer": None,
                "ai_feedback_unavailable": False,
            })
        else:
            # SHORT_ANSWER or other subjective formats
            if not ans:
                subjective_empty[q.question_id] = {
                    "score": 0,
                    "feedback": "No answer was submitted. 0 points awarded.",
                    "comparison_to_model_answer": f"Model answer: {q.model_answer or ''}",
                    "ai_feedback_unavailable": False,
                }
            else:
                subjective_to_grade.append({
                    "question_id": q.question_id,
                    "prompt": q.prompt,
                    "model_answer": q.model_answer or "",
                    "points": max_points,
                    "student_answer": ans,
                })

    subjective_results: Dict[str, Dict[str, Any]] = {}
    if subjective_to_grade:
        try:
            subjective_results = evaluate_subjective_answers_batch(subjective_to_grade)
        except Exception:
            # Resilient fallback: preserve objective scores, award 0 with safe notice
            for item in subjective_to_grade:
                subjective_results[item["question_id"]] = {
                    "score": 0,
                    "feedback": "AI evaluation feedback is temporarily unavailable.",
                    "comparison_to_model_answer": f"Model answer reference: {item['model_answer']}",
                    "ai_feedback_unavailable": True,
                }

    # Assemble subjective evaluations back into report
    for q in questions:
        if q.question_type != "MULTIPLE_CHOICE":
            max_points = int(q.points or 10)
            sub_eval = subjective_empty.get(q.question_id) or subjective_results.get(q.question_id, {
                "score": 0,
                "feedback": "AI evaluation feedback is temporarily unavailable.",
                "comparison_to_model_answer": f"Model answer reference: {q.model_answer or ''}",
                "ai_feedback_unavailable": True,
            })
            total_score += sub_eval["score"]
            evaluations_list.append({
                "question_id": q.question_id,
                "question_type": q.question_type,
                "score": sub_eval["score"],
                "max_points": max_points,
                "correct": None,
                "correct_option": None,
                "feedback": sub_eval["feedback"],
                "comparison_to_model_answer": sub_eval["comparison_to_model_answer"],
                "ai_feedback_unavailable": sub_eval.get("ai_feedback_unavailable", False),
            })

    return {
        "total_score": total_score,
        "max_score": max_score,
        "evaluations": evaluations_list,
    }
