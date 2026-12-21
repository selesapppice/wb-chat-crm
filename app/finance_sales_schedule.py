"""Resumable read-only import of the WB sales report on the pilot."""

import asyncio
import json
import logging
from datetime import date, datetime, timedelta, timezone
from functools import partial
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from .account_registry import pilot_reader_scope
from .analytics_calendar import MOSCOW
from .config import Settings
from .models import SyncState


ACCOUNT = "zhelezoglo"
SOURCE = "finance_sales_auto"
COLLECTION_SCOPE = "cabinet_reports_v2"
HISTORY_START = date(2024, 1, 29)
logger = logging.getLogger(__name__)


def pilot_database(settings: Settings) -> Path | None:
    if settings.demo_mode or settings.active_account_ids != (ACCOUNT,):
        return None
    try:
        url = make_url(settings.database_url)
    except ArgumentError:
        return None
    path = url.database or ""
    if (url.drivername != "sqlite" or url.host or url.query or not path or path == ":memory:"
            or path.replace("\\", "/").startswith("//") or path.lower().startswith("file:")):
        return None
    database = Path(path)
    return database if database.is_file() else None


def writes_disabled(settings: Settings) -> bool:
    return not any((settings.allow_send_messages, settings.allow_return_actions,
                    settings.allow_review_answers, settings.allow_question_answers))


def permitted(settings: Settings) -> bool:
    if not settings.finance_sales_auto_refresh or settings.host != "127.0.0.1":
        return False
    database = pilot_database(settings)
    if database is None:
        return False
    if settings.public_origin:
        return (settings.finance_sales_server_refresh and settings.require_existing_database
                and database.is_absolute())
    return not settings.database_url.startswith("sqlite:////") and writes_disabled(settings)


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def _checkpoint(raw, today):
    if not raw:
        return None
    try:
        data = json.loads(raw)
        start, end = date.fromisoformat(data["start"]), date.fromisoformat(data["end"])
        cursor = data["rrd_id"]
        if (start < HISTORY_START or start > end or end > today
                or end - start > timedelta(days=30) or type(cursor) is not int or cursor < 0):
            return None
        return start, end, cursor
    except (ValueError, KeyError, TypeError):
        return None


def retry_time(raw):
    try:
        value = datetime.fromisoformat(json.loads(raw)["retry_at"])
        return value.astimezone(timezone.utc) if value.tzinfo else None
    except (ValueError, KeyError, TypeError):
        return None


def current_scope(raw):
    try:
        return json.loads(raw).get("scope") == COLLECTION_SCOPE
    except (ValueError, TypeError, AttributeError):
        return False


def history_coverage(row, today):
    """Progress in calendar days, never a percentage of all WB records.

    A checkpoint moves to the next date window only after HTTP 204. Before
    the first full pass its start therefore proves the completed prefix.
    Later daily refreshes retain the previous full-pass boundary.
    """
    if not row or not current_scope(row.cursor) or today < HISTORY_START:
        return None
    through = None
    if row.last_success_at:
        through = min(today, _utc(row.last_success_at).astimezone(MOSCOW).date())
    else:
        checkpoint = _checkpoint(row.cursor, today)
        if checkpoint and checkpoint[0] > HISTORY_START:
            through = checkpoint[0] - timedelta(days=1)
    total = (today - HISTORY_START).days + 1
    checked = max(0, (through - HISTORY_START).days + 1) if through else 0
    return {"start": HISTORY_START.isoformat(), "through": through.isoformat() if through else None,
            "target": today.isoformat(), "checked_days": checked, "total_days": total,
            "percent": round(100 * checked / total, 1),
            "label": (f"Периоды по {through:%d.%m.%Y} загружены" if through else
                      f"Начинаем загрузку истории с {HISTORY_START:%d.%m.%Y}"),
            "note": "Прогресс по датам, а не процент всех записей WB. Текущий незавершённый период не учтён."}


def _save(db, row, *, status, now, checkpoint=None, error=None, added=0, success=False, retry_at=None):
    row.status = status
    row.last_sync_at = now
    row.last_error = error
    progress = {"scope": COLLECTION_SCOPE}
    if checkpoint:
        progress.update(start=checkpoint[0].isoformat(), end=checkpoint[1].isoformat(),
                        rrd_id=checkpoint[2], retry_at=retry_at)
    row.cursor = json.dumps(progress)
    row.last_result_count = added
    row.last_changed = bool(added)
    if success:
        row.last_success_at = now
    db.commit()


async def refresh_once(sessions, settings, *, importer=None, clock=None):
    if not permitted(settings):
        return "disabled"
    now = (clock or (lambda: datetime.now(timezone.utc)))()
    today = now.astimezone(MOSCOW).date()
    if now.astimezone(MOSCOW).hour < 6:
        return "before_06_msk"
    with sessions() as db:
        if not pilot_reader_scope(db, settings.active_account_ids):
            return "account_disabled"
        row = db.scalar(select(SyncState).where(SyncState.account_id == ACCOUNT, SyncState.source == SOURCE))
        if row is None:
            row = SyncState(account_id=ACCOUNT, source=SOURCE)
            db.add(row)
            db.flush()
        if not current_scope(row.cursor):
            # Earlier versions limited history and omitted reportId. Replay
            # once using the documented account/report/row identity.
            row.last_success_at = None
            row.cursor = None
            row.status = "pending"
            row.last_error = None
        if row.status == "success" and row.last_success_at and _utc(row.last_success_at).astimezone(MOSCOW).date() == today:
            return "fresh"
        if row.status == "error" and row.last_sync_at:
            provider_retry = retry_time(row.cursor)
            if provider_retry and now < provider_retry:
                return "backoff"
            wait = timedelta(hours=12 if row.last_error in {"basic_token_requires_12_hours", "unconfirmed_token_quota", "test_token_rejected"} else 1)
            if now - _utc(row.last_sync_at) < wait:
                return "backoff"
        checkpoint = _checkpoint(row.cursor, today)
        if checkpoint is None:
            # Financial reports have their own history, not the 90-day
            # retention of the separate supplier/orders and supplier/sales APIs.
            start = max(HISTORY_START, today - timedelta(days=8)) if row.last_success_at else HISTORY_START
            checkpoint = start, min(start + timedelta(days=30), today), 0
        _save(db, row, status="running", now=now, checkpoint=checkpoint)

    if importer is None:
        from tools.sync_order_sales import sync
        importer = partial(sync, scheduled=True)
    start, end, cursor = checkpoint
    job = asyncio.create_task(asyncio.to_thread(importer, start.isoformat(), end.isoformat(), cursor, 3))
    try:
        result = await asyncio.shield(job)
    except asyncio.CancelledError:
        # Cancelling to_thread does not stop its worker. Keep the lifespan (and
        # database ownership lock) alive until the importer has closed its DB.
        # The saved pre-request cursor is safe to replay after restart.
        try:
            await job
        except Exception:
            pass
        raise
    except Exception:
        result = {"status": "import_failed"}

    with sessions() as db:
        row = db.scalar(select(SyncState).where(SyncState.account_id == ACCOUNT, SyncState.source == SOURCE))
        if row is None or _checkpoint(row.cursor, today) != checkpoint:
            return "checkpoint_changed"
        status = result.get("status") if isinstance(result, dict) else None
        added = result.get("added", 0) if isinstance(result, dict) else 0
        if type(added) is not int or added < 0:
            status = "invalid_result"
            added = 0
        updated = result.get("updated", 0) if isinstance(result, dict) else 0
        conflicts = result.get("conflicts", 0) if isinstance(result, dict) else 0
        if type(updated) is not int or updated < 0 or type(conflicts) is not int or conflicts < 0:
            status = "invalid_result"
            updated = conflicts = 0
        changed = added + updated
        warning = f"sales_report_conflicts:{conflicts}" if conflicts else None
        if conflicts:
            # Do not advance past contradictory evidence: otherwise a later
            # clean page erases the warning and declares the history complete.
            _save(db, row, status="error", now=now, checkpoint=checkpoint,
                  added=changed, error=warning)
            return "sales_report_conflicts"
        if status == "page_limit":
            next_id = result.get("next_rrd_id")
            if type(next_id) is int and next_id > cursor:
                _save(db, row, status="running", now=now, checkpoint=(start, end, next_id), added=changed, error=warning)
                return "page_limit"
            status = "invalid_cursor"
        if status == "complete":
            following = end + timedelta(days=1)
            if following <= today:
                _save(db, row, status="running", now=now,
                      checkpoint=(following, min(following + timedelta(days=30), today), 0), added=changed, error=warning)
                return "next_window"
            _save(db, row, status="success", now=now, added=changed, success=True, error=warning)
            return "complete"
        _save(db, row, status="error", now=now, checkpoint=checkpoint,
              error=status or "import_failed", added=changed,
              retry_at=result.get("retry_at") if isinstance(result, dict) and status == "wb_rate_limited" else None)
        return status or "import_failed"


async def finance_sales_loop(sessions, settings):
    await asyncio.sleep(45)
    while True:
        result = None
        try:
            result = await refresh_once(sessions, settings)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Не удалось обновить отчёт о реализации WB; сохранённая позиция будет использована при повторе.")
        # A completed window can advance after the 62-second provider gate.
        await asyncio.sleep(90 if result in {"next_window", "page_limit"} else 900)
