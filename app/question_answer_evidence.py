"""Distinguish confirmed absence of a question answer from an incomplete capture."""
from sqlalchemy import case, func, or_
from .question_repository import QuestionSnapshot

def answer_state(row):
    if row.is_answered or (row.answer_text and row.answer_text.strip()):
        return "answered"
    return "unanswered" if row.answer_evidence == "unanswered" else "unknown"

def answer_state_sql():
    row=QuestionSnapshot
    return case((or_(row.is_answered.is_(True),func.length(func.trim(row.answer_text))>0),"answered"),
                (row.answer_evidence=="unanswered","unanswered"),else_="unknown")
