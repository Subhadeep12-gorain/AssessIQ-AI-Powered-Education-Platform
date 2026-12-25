"""
routers/ai.py — Backend AI endpoints (Tutor, Subjective Grading, Practice Generation).

All OpenRouter calls are executed server-side using OPENROUTER_API_KEY so no
secrets are ever shipped to or stored in browser JavaScript.
"""

from typing import Any, Dict, List, Optional
import json
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies import get_current_user, get_db, require_teacher
from models import Class, Enrollment, Quiz, Submission, User
from openrouter import chat_completion, extract_json_payload

router = APIRouter(prefix="/ai", tags=["AI"])

ANSWER_KEYS = {"correct", "correctAnswer", "correctAnswers", "correct_answer", "sampleAnswer", "answer"}


class TutorRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=4000)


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


def _strip_question_answers(questions: list) -> List[dict]:
    """Removes answer keys from question dicts so unsubmitted quiz answers are never exposed."""
    return [
        {k: v for k, v in q.items() if k not in ANSWER_KEYS}
        for q in (questions or [])
        if isinstance(q, dict)
    ]


async def _build_student_context(user: User, db: AsyncSession) -> Dict[str, Any]:
    enroll_res = await db.execute(
        select(Class)
        .join(Enrollment, Enrollment.class_id == Class.id)
        .where(Enrollment.student_id == user.id, Class.is_deleted == 0)
    )
    classes = enroll_res.scalars().all()
    class_ids = [c.id for c in classes]
    class_names = {c.id: c.name for c in classes}

    sub_res = await db.execute(
        select(Submission)
        .where(Submission.student_id == user.id)
        .order_by(Submission.submitted_at.desc())
    )
    submissions = sub_res.scalars().all()
    submitted_quiz_ids = {s.quiz_id for s in submissions}

    quizzes: List[Quiz] = []
    if class_ids:
        quiz_res = await db.execute(
            select(Quiz)
            .where(Quiz.class_id.in_(class_ids), Quiz.status == "published")
            .order_by(Quiz.created_at.desc())
        )
        quizzes = quiz_res.scalars().all()

    quiz_titles = {q.id: q.title for q in quizzes}

    quiz_items = []
    for q in quizzes[:20]:
        is_submitted = q.id in submitted_quiz_ids
        quiz_items.append({
            "id": q.id,
            "title": q.title,
            "class_name": class_names.get(q.class_id, "Unknown"),
            "type": q.type,
            "difficulty": q.difficulty,
            "bloom_level": q.bloom_level,
            "total_marks": q.total_marks,
            "duration": q.duration,
            "deadline": q.deadline.isoformat() if q.deadline else None,
            "submitted": is_submitted,
            "questions": (q.questions or []) if is_submitted else _strip_question_answers(q.questions or []),
        })

    submission_items = [
        {
            "quiz_id": s.quiz_id,
            "quiz_title": quiz_titles.get(s.quiz_id, f"Quiz {s.quiz_id}"),
            "status": s.status,
            "mcq_score": s.mcq_score,
            "mcq_total": s.mcq_total,
            "manual_score": s.manual_score,
            "manual_total": s.manual_total,
            "percentage": s.percentage,
            "feedback": s.feedback,
            "submitted_at": s.submitted_at.isoformat() if s.submitted_at else None,
        }
        for s in submissions[:20]
    ]

    return {
        "user": {"id": user.id, "name": user.name, "role": user.role},
        "classes": [{"id": c.id, "name": c.name, "code": c.code} for c in classes],
        "assessments": quiz_items,
        "submissions": submission_items,
    }


async def _build_teacher_context(user: User, db: AsyncSession) -> Dict[str, Any]:
    class_res = await db.execute(
        select(Class).where(Class.teacher_id == user.id, Class.is_deleted == 0)
    )
    classes = class_res.scalars().all()
    class_names = {c.id: c.name for c in classes}

    quiz_res = await db.execute(
        select(Quiz).where(Quiz.teacher_id == user.id).order_by(Quiz.created_at.desc())
    )
    quizzes = quiz_res.scalars().all()
    quiz_ids = [q.id for q in quizzes]
    quiz_titles = {q.id: q.title for q in quizzes}

    submissions: List[Submission] = []
    if quiz_ids:
        sub_res = await db.execute(
            select(Submission)
            .where(Submission.quiz_id.in_(quiz_ids))
            .order_by(Submission.submitted_at.desc())
        )
        submissions = sub_res.scalars().all()

    return {
        "user": {"id": user.id, "name": user.name, "role": user.role},
        "classes": [{"id": c.id, "name": c.name, "code": c.code} for c in classes],
        "assessments": [
            {
                "id": q.id,
                "title": q.title,
                "class_name": class_names.get(q.class_id, "Unknown"),
                "type": q.type,
                "difficulty": q.difficulty,
                "bloom_level": q.bloom_level,
                "total_marks": q.total_marks,
                "status": q.status,
                "question_count": len(q.questions or []),
            }
            for q in quizzes[:25]
        ],
        "submissions": [
            {
                "id": s.id,
                "quiz_id": s.quiz_id,
                "quiz_title": quiz_titles.get(s.quiz_id, f"Quiz {s.quiz_id}"),
                "student_id": s.student_id,
                "percentage": s.percentage,
                "status": s.status,
                "submitted_at": s.submitted_at.isoformat() if s.submitted_at else None,
            }
            for s in submissions[:25]
        ],
    }


async def _build_parent_context(user: User, db: AsyncSession) -> Dict[str, Any]:
    children_emails = user.children_emails or []
    children_summary = []

    if children_emails:
        stu_res = await db.execute(
            select(User).where(User.email.in_(children_emails), User.role == "student")
        )
        students = stu_res.scalars().all()

        for student in students:
            sub_res = await db.execute(
                select(Submission)
                .where(Submission.student_id == student.id)
                .order_by(Submission.submitted_at.desc())
            )
            subs = sub_res.scalars().all()
            quiz_ids = [s.quiz_id for s in subs]
            quiz_titles = {}
            if quiz_ids:
                q_res = await db.execute(select(Quiz).where(Quiz.id.in_(quiz_ids)))
                quiz_titles = {q.id: q.title for q in q_res.scalars().all()}

            children_summary.append({
                "id": student.id,
                "name": student.name,
                "email": student.email,
                "submissions": [
                    {
                        "quiz_id": s.quiz_id,
                        "quiz_title": quiz_titles.get(s.quiz_id, f"Quiz {s.quiz_id}"),
                        "percentage": s.percentage,
                        "status": s.status,
                        "submitted_at": s.submitted_at.isoformat() if s.submitted_at else None,
                    }
                    for s in subs[:20]
                ],
            })

    return {
        "user": {"id": user.id, "name": user.name, "role": user.role},
        "children": children_summary,
    }


async def _build_admin_context(user: User, db: AsyncSession) -> Dict[str, Any]:
    teacher_count = (await db.execute(select(func.count()).select_from(User).where(User.role == "teacher"))).scalar_one()
    student_count = (await db.execute(select(func.count()).select_from(User).where(User.role == "student"))).scalar_one()
    class_count = (await db.execute(select(func.count()).select_from(Class))).scalar_one()
    quiz_count = (await db.execute(select(func.count()).select_from(Quiz))).scalar_one()
    submission_count = (await db.execute(select(func.count()).select_from(Submission))).scalar_one()

    return {
        "user": {"id": user.id, "name": user.name, "role": user.role},
        "platform_stats": {
            "total_teachers": teacher_count,
            "total_students": student_count,
            "total_classes": class_count,
            "total_assessments": quiz_count,
            "total_submissions": submission_count,
        },
    }


async def build_tutor_context(user: User, db: AsyncSession) -> Dict[str, Any]:
    """Builds role-scoped tutor context from SQLite using only the logged-in user's data."""
    role = (user.role or "").lower()
    if role == "student":
        return await _build_student_context(user, db)
    if role == "teacher":
        return await _build_teacher_context(user, db)
    if role == "parent":
        return await _build_parent_context(user, db)
    if role == "admin":
        return await _build_admin_context(user, db)
    return {"user": {"id": user.id, "name": user.name, "role": user.role}}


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
    db: AsyncSession = Depends(get_db),
):
    """Context-aware AI Tutor endpoint backed strictly by the logged-in user's DB data."""
    context_data = await build_tutor_context(current_user, db)
    context_str = json.dumps(context_data)[:10000]
    system_prompt = (
        f"You are the AssessIQ AI Tutor. The user you are talking to is a(n): {current_user.role}. "
        f"Current User Data: {context_str}. "
        "Answer their question accurately based on this data. "
        "Never reveal answers to unsubmitted quizzes. Be helpful, concise, and professional."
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
