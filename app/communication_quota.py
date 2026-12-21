"""Coordinate background and manual reads of WB's two communication lists."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from .wb_rate_limits import wb_http_status
from .models import CommunicationListSlot, SyncState, utcnow
from .wb_case_client import basic_wb_token
from .product_report_access import cached_communication_seller

verified_communication_reads = cached_communication_seller


LIST_SOURCES = ("feedbacks", "questions")
COMMUNICATION_SOURCES = (*LIST_SOURCES, "feedback_links", "feedback_archive")
BASIC_INTERVAL = timedelta(minutes=12)


def background_source_order(session: Session, account_id: str, token: str) -> tuple[str, ...]:
    """Rotate list workers after the last durable reservation to avoid starvation."""
    order = ("feedbacks", "feedback_links", "questions", "feedback_archive")
    if not basic_wb_token(token):
        return order
    slot = session.get(CommunicationListSlot, account_id)
    if slot is None or slot.last_source not in order:
        return order
    start = order.index(slot.last_source) + 1
    return order[start:] + order[:start]


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def list_refresh_minutes(state: SyncState | None, token: str, configured: int, *, verified=False) -> int:
    if verified and state and state.status in ("running", "error"):
        return 1 if state.status == "running" else 3
    if state is not None and state.status == "running":
        return 12 if basic_wb_token(token) else 1
    return max(0, configured)


def list_wait(session: Session, account_id: str, source: str, token: str, *,
              now: datetime | None = None, freshness_minutes: int = 10, verified=False) -> tuple[str, datetime | None] | None:
    """Compute the same next turn for the source panel and the worker."""
    if source not in COMMUNICATION_SOURCES:
        raise ValueError("Неизвестный список WB")
    now = _utc(now or utcnow())
    states = {row.source: row for row in session.scalars(select(SyncState).where(
        SyncState.account_id == account_id, SyncState.source.in_(COMMUNICATION_SOURCES)))}
    pauses = [row for row in states.values()
                   if row.last_sync_at and (wb_http_status(row.last_error) == 429 or
                       (not verified and row.source in ("feedback_links", "feedback_archive") and row.status == "error"))]
    if pauses:
        latest = max(pauses, key=lambda row: _utc(row.last_sync_at))
        retry_at = _utc(latest.last_sync_at) + timedelta(hours=3)
        if retry_at > now:
            reason = ("WB ограничил общую частоту запросов отзывов и вопросов."
                      if wb_http_status(latest.last_error) == 429 else
                      "Общая пауза после ошибки догрузки отзывов; ограничение частоты WB не подтверждено.")
            return reason, retry_at
    # All four verified readers still share one durable HTTP slot. An archive
    # format or service error is local to that source, a WB 429 is shared.
    if verified or not basic_wb_token(token):
        return None

    slot = session.get(CommunicationListSlot, account_id)
    # Existing installations may have made their latest request before this table existed.
    recent = [(row.source, _utc(row.last_sync_at)) for row in states.values() if row.last_sync_at
              and not (row.source not in LIST_SOURCES and row.status == "running")
              # No missing links means a local scan only. A real request still
              # has its durable reservation below, including across restarts.
              and not (slot is not None and row.source == "feedback_links"
                       and row.status == "success" and row.last_result_count == 0
                       and row.last_changed is False and not row.last_error)]
    if slot is not None:
        recent.append((slot.last_source, _utc(slot.reserved_at)))
    if not recent:
        return None
    last_source, last_time = max(recent, key=lambda pair: pair[1])
    next_time = last_time + BASIC_INTERVAL
    if next_time > now:
        return "Отзывы и вопросы используют общий интервал базового токена WB.", next_time
    if last_source == source and source in LIST_SOURCES:
        peer = "questions" if source == "feedbacks" else "feedbacks"
        other = states.get(peer)
        if other and other.last_sync_at:
            delay = timedelta(minutes=list_refresh_minutes(other, token, freshness_minutes))
            if wb_http_status(other.last_error) in (401, 403):
                delay = timedelta(days=1)
            if _utc(other.last_sync_at) + delay > now:
                return None
        name = "вопросов" if peer == "questions" else "отзывов"
        return f"Следующий запрос базового токена отведён для {name}.", None
    return None


def reserve_list_turn(session: Session, account_id: str, source: str, token: str, *,
                      now: datetime | None = None, freshness_minutes: int = 10, verified=False) -> bool:
    """Claim the slot durably before I/O, using a session with no pending writes."""
    now = _utc(now or utcnow())
    wait = list_wait(session, account_id, source, token, now=now, freshness_minutes=freshness_minutes, verified=verified)
    session.rollback()
    if wait:
        return False
    if verified or not basic_wb_token(token):
        return True

    claim = insert(CommunicationListSlot).values(account_id=account_id, last_source=source, reserved_at=now)
    claimed = session.execute(claim.on_conflict_do_update(
        index_elements=[CommunicationListSlot.account_id],
        set_={"last_source": source, "reserved_at": now},
        where=CommunicationListSlot.reserved_at <= now - BASIC_INTERVAL,
    ))
    acquired = claimed.rowcount == 1
    session.commit()
    return acquired
