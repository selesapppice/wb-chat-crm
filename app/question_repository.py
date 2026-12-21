"""Read-only WB Questions API ingestion into the local CRM repository.

Official schema: https://dev.wildberries.ru/docs/openapi/customer-communication
GET /api/v1/questions, with isAnswered/take/skip/order parameters.
Only selected question fields are retained; credentials and HTTP headers are not.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from .wb_rate_limits import wb_http_status
from .config import Settings
from .account_registry import is_enabled_account
from .communication_quota import list_refresh_minutes, reserve_list_turn, verified_communication_reads
from .database import Base
from .feedback_paging import sync_feedback_pages
from .models import SyncState, utcnow
from .wb_case_client import WBCaseClient, basic_wb_token, communication_page_items


class QuestionSnapshot(Base):
    __tablename__ = "question_snapshots"
    __table_args__ = (
        UniqueConstraint("account_id", "question_id", name="uq_question_snapshot_account_question"),
        Index("ix_question_snapshots_account_created", "account_id", "question_created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    question_id: Mapped[str] = mapped_column(String(180), index=True)
    nm_id: Mapped[str | None] = mapped_column(String(80), index=True, nullable=True)
    supplier_article: Mapped[str | None] = mapped_column(String(180), nullable=True)
    product_name: Mapped[str | None] = mapped_column(String(300), nullable=True)
    text: Mapped[str] = mapped_column(Text, default="")
    answer_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    state: Mapped[str | None] = mapped_column(String(120), nullable=True)
    is_answered: Mapped[bool] = mapped_column(Boolean, default=False)
    answer_evidence: Mapped[str | None] = mapped_column(String(20), nullable=True)
    was_viewed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    is_warned: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    wb_indicators: Mapped[str | None] = mapped_column(Text, nullable=True)
    wb_indicators_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    question_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    answer_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


def _date(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _text(value: Any) -> str | None:
    if type(value) in (str, int):
        result = str(value).strip()
        return result or None
    return None


def question_fields(raw: dict[str, Any], is_answered: bool) -> dict[str, Any] | None:
    question_id = _text(raw.get("id"))
    if not question_id:
        return None
    product = raw.get("productDetails") if isinstance(raw.get("productDetails"), dict) else {}
    answer = raw.get("answer") if isinstance(raw.get("answer"), dict) else {}
    return {
        "question_id": question_id,
        "nm_id": _text(product.get("nmId")),
        "supplier_article": _text(product.get("supplierArticle")),
        "product_name": _text(product.get("productName")),
        "text": _text(raw.get("text")),
        "answer_text": _text(answer.get("text")),
        "state": _text(raw.get("state")),
        "is_answered": is_answered or bool(_text(answer.get("text"))),
        "was_viewed": raw.get("wasViewed") if isinstance(raw.get("wasViewed"), bool) else None,
        "is_warned": raw.get("isWarned") if isinstance(raw.get("isWarned"), bool) else None,
        "question_created_at": _date(raw.get("createdDate")),
        "answer_created_at": _date(answer.get("createDate")),
    }


def merge_question_fields(row: QuestionSnapshot, fields: dict, observed_at: datetime, *, official: bool) -> bool:
    last = row.last_seen_at
    observed_at = observed_at.astimezone(timezone.utc) if observed_at.tzinfo else observed_at.replace(tzinfo=timezone.utc)
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    fresh = last is None or observed_at >= last
    has_answer = bool(row.answer_text or row.is_answered)
    changed = False
    for key, value in fields.items():
        if value is None:
            continue
        prior = getattr(row, key)
        if isinstance(prior, datetime) and prior.tzinfo is None:
            prior = prior.replace(tzinfo=timezone.utc)
        if not fresh:
            if prior not in (None, "") or key in ("was_viewed", "is_warned", "is_answered"):
                continue
            if key in ("answer_text", "answer_created_at") and (
                not has_answer or (row.answer_text and fields.get("answer_text") != row.answer_text)
            ):
                continue
        if key == "is_answered" and not value and has_answer:
            continue
        if key == "state" and has_answer and (
            value in ("new", "suppliersPortalSynch") or (not official and prior in ("none", "wbRu"))
        ):
            continue
        if prior != value:
            if (key in ("nm_id", "text") and prior) or (key in ("is_answered", "answer_text") and value):
                row.wb_indicators = None
                row.wb_indicators_at = None
            setattr(row, key, value)
            changed = True
    # Only a known official list or actual answer proves the answer state.
    evidence = "answered" if row.is_answered or (row.answer_text and row.answer_text.strip()) else (
        "unanswered" if official and fresh and fields.get("is_answered") is False else None)
    if evidence and row.answer_evidence != evidence:
        row.answer_evidence = evidence
        changed = True
    if fresh:
        row.last_seen_at = observed_at
    return changed


def question_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return communication_page_items(payload, "questions")


async def fetch_questions(
    token: str,
    settings: Settings,
    *,
    max_per_status: int = 3000,
) -> tuple[list[tuple[dict[str, Any], bool]], bool]:
    """Fetch both answer states, with the documented 10k offset ceiling."""
    page_size = 1000
    max_per_status = max(1, min(max_per_status, 10000))
    records: list[tuple[dict[str, Any], bool]] = []
    truncated = False
    async with WBCaseClient(
        token,
        settings.wb_feedbacks_api_base_url,
        settings.wb_marketplace_api_base_url,
        settings.wb_returns_api_base_url,
    ) as client:
        for is_answered in (False, True):
            skip = 0
            while skip < max_per_status:
                take = min(page_size, max_per_status - skip)
                page = await client.list_question_page(answered=is_answered, take=take, skip=skip)
                records.extend((item, is_answered) for item in page)
                skip += len(page)
                if len(page) < take:
                    break
                if skip >= max_per_status:
                    truncated = True
    return records, truncated


async def sync_question_cache(
    session: Session,
    settings: Settings,
    account_id: str,
    token: str,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Refresh one account's questions. Call from the existing background worker."""
    if not is_enabled_account(session, account_id, settings.active_account_ids):
        return {"questions": 0, "changed": False, "skipped": True}
    now = utcnow()
    state = session.scalar(select(SyncState).where(SyncState.account_id == account_id, SyncState.source == "questions"))
    if state and wb_http_status(state.last_error) in (429, 401, 403) and state.last_sync_at:
        last = state.last_sync_at
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        pause = timedelta(hours=3 if wb_http_status(state.last_error) == 429 else 24)
        if now - last < pause:
            session.rollback()
            return {"questions": 0, "changed": False, "skipped": "backoff"}
    verified = verified_communication_reads(account_id, token, settings)
    if not force and state and state.last_sync_at:
        last = state.last_sync_at
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        minutes = list_refresh_minutes(state, token, settings.feedback_cache_minutes, verified=verified)
        if now - last < timedelta(minutes=minutes):
            session.rollback()
            return {"questions": 0, "changed": False, "skipped": True}
    session.rollback()
    if not reserve_list_turn(session, account_id, "questions", token, now=now,
                             freshness_minutes=settings.feedback_cache_minutes, verified=verified):
        return {"questions": 0, "changed": False, "skipped": "quota"}
    basic = not verified and basic_wb_token(token)
    async with WBCaseClient(token, settings.wb_feedbacks_api_base_url, settings.wb_marketplace_api_base_url,
                            settings.wb_returns_api_base_url) as client:
        if verified:
            client.verify_communication_reads(account_id, settings)
        result = await sync_feedback_pages(
            session, account_id, "questions", client.list_question_page,
            lambda db, rows, answered: _apply_official_question_page(db, account_id, rows, answered),
            page_size=500 if basic else 100, page_budget=1 if basic else 4, now=utcnow,
        )
    return {**result, "partial": result.get("partial", False)}


def _apply_official_question_page(session: Session, account_id: str, records: list[dict], answered: bool) -> bool:
    changed = False
    now = utcnow()
    seen: dict[str, QuestionSnapshot] = {}
    for raw in records:
        fields = question_fields(raw, answered)
        if fields is None:
            continue
        question_id = fields.pop("question_id")
        row = seen.get(question_id)
        if row is None:
            row = session.scalar(select(QuestionSnapshot).where(
                QuestionSnapshot.account_id == account_id,
                QuestionSnapshot.question_id == question_id,
            ))
        if row is None:
            row = QuestionSnapshot(account_id=account_id, question_id=question_id)
            session.add(row)
            changed = True
        seen[question_id] = row
        if merge_question_fields(row, fields, now, official=True):
            changed = True

    return changed
