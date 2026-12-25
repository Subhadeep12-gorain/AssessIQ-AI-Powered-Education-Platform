"""
routers/ai.py — Backend AI endpoints (Tutor, Subjective Grading, Practice Generation).

All OpenRouter calls are executed server-side using OPENROUTER_API_KEY so no
secrets are ever shipped to or stored in browser JavaScript.
"""

from typing import Any, Dict, Optional
import json
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from dependencies import get_current_user, require_teacher
from models import User
from openrouter import chat_completion, extract_json_payload

router = APIRouter(prefix="/ai", tags=["AI"])


class TutorRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=4000)
    context_data: Optional[Dict[str, Any]] = None


class GradeSubjectiveRequest(BaseModel):
    question_text: str = Field(..., min_length=1, max_length=8000)
    student_answer: str = Field(default="", max_length=16000)
    max_marks: float = Field(..., gt=0, le=1000)


class GeneratePracticeRequest(BaseModel):
    topic: str = Field(..., min_length=1, max_length=300)
    type: str = "Mix"
    difficulty: str = "Medium"
    total_marks: float = Field(default=20, gt=0, le=500)
    raw_text_context: Optional[str] = None


def _map_practice_type(q_type: str) -> str:
    """Maps UI question type labels to normalized JSON type strings."""
    mapping = {
        "Short Answer": "short",
        "Long Answer": "long",
        "MSQ (Multiple Select)": "msq",
        "MSQ": "msq",
        "True / False": "true_false",
        "True/False": "true_false",
        "Fill in the Blank": "fill_blank",
        "Fill in Blank": "fill_blank",
        "Case Study": "case_study",
        "Matching": "matching",
        "Mix": "mcq or short or long or true_false",
    }
    return mapping.get(q_type, "mcq")


@router.post("/tutor")
async def ask_tutor(
    body: TutorRequest,
    current_user: User = Depends(get_current_user),
):
    """Context-aware AI Tutor endpoint for authenticated users."""
    context_str = json.dumps(body.context_data or {})[:6000]
    system_prompt = (
        f"You are the AssessIQ AI Tutor. The user you are talking to is a(n): {current_user.role}. "
        f"Current Platform State Data: {context_str}. "
        "Answer their question accurately based on this data. Be helpful, concise, and professional."
    )
    reply = await chat_completion(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": body.question},
        ],
        max_tokens=1024,
    )
    return {"reply": reply}


@router.post("/grade-subjective")
async def grade_subjective(
    body: GradeSubjectiveRequest,
    teacher: User = Depends(require_teacher),
):
    """Generates AI grading feedback and a suggested score for a subjective answer."""
    prompt = f"""You are an expert teacher grading a student's answer.
Question: "{body.question_text}"
Student's Answer: "{body.student_answer}"
Max Marks Possible: {body.max_marks}

Analyze the student's answer and determine a fair score based on accuracy, depth, and clarity.
You MUST return your response as a valid, pure JSON object without any markdown formatting.
The JSON object MUST have this exact structure:
{{
    "feedback": "Constructive feedback addressed to the student explaining what they did well and what they missed.",
    "suggestedScore": <number between 0 and {body.max_marks}>,
    "logic": "Brief explanation of your grading logic for the teacher."
}}"""

    content = await chat_completion([{"role": "user", "content": prompt}], max_tokens=1024)
    result = extract_json_payload(content, dict)

    try:
        suggested_score = float(result.get("suggestedScore", 0))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="AI returned invalid score value.") from exc

    suggested_score = max(0.0, min(float(body.max_marks), suggested_score))
    return {
        "feedback": str(result.get("feedback", "")),
        "suggestedScore": suggested_score,
        "logic": str(result.get("logic", "")),
    }


@router.post("/generate-practice")
async def generate_practice(
    body: GeneratePracticeRequest,
    current_user: User = Depends(get_current_user),
):
    """Generates practice or fallback quiz questions server-side via OpenRouter."""
    num_qs = 3 if body.total_marks <= 20 else 5 if body.total_marks <= 50 else 8
    marks_per_q = max(1, round(body.total_marks / num_qs))
    json_type = _map_practice_type(body.type)

    context_block = ""
    if body.raw_text_context:
        context_block = (
            "\nUse the following extracted document text as the strict source material for your questions:\n"
            f'"""\n{body.raw_text_context[:15000]}\n"""\n'
        )

    prompt = f"""You are an expert exam creator for AssessIQ. Generate exactly {num_qs} questions of type '{body.type}' and difficulty '{body.difficulty}' about the topic: '{body.topic}'.{context_block}
You MUST return your response as a valid, pure JSON array of objects without any markdown formatting like ```json.
The JSON objects MUST have this exact structure:
[
  {{
    "id": "q_ai_unique_id",
    "type": "{json_type}",
    "text": "The question text",
    "options": ["Option A", "Option B", "Option C", "Option D"],
    "correct": "Option A",
    "maxMarks": {marks_per_q}
  }}
]"""

    content = await chat_completion([{"role": "user", "content": prompt}], max_tokens=4096)
    questions = extract_json_payload(content, list)

    timestamp = int(time.time() * 1000)
    normalized = []
    for idx, q in enumerate(questions):
        if not isinstance(q, dict):
            continue
        item = dict(q)
        item["id"] = f"q_ai_{timestamp}_{idx}"
        item["type"] = str(item.get("type", "mcq")).lower()
        correct_val = item.get("correct") or item.get("correctAnswer") or item.get("correct_answer") or ""
        item["correct"] = correct_val
        item["correctAnswer"] = correct_val
        if "maxMarks" not in item:
            item["maxMarks"] = marks_per_q
        normalized.append(item)

    return {"questions": normalized}
