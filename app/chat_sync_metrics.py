"""Intervals between confirmed chat checks. A check is not a message delivery."""
from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from . import watch_state
from .config import Settings
from .local_sleep import local_sleep_periods
from .models import SyncLog


# Upper end of the target polling interval (SYNC-01), not a WB outage threshold.
GAP_SECONDS = 60


def chat_gap_threshold_seconds(settings: Settings, account_id: str) -> int:
    threshold = max(180, settings.sync_interval_seconds * 3)
    if not watch_state.is_hot(account_id, settings.watch_ttl_seconds):
        threshold = max(threshold, settings.cold_sync_interval_seconds * 2)
    return threshold


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _gap_history(db, account_id, gaps, now):
    """Describe the last five intervals using only safe counts and observed timings."""
    if not gaps:
        return []
    first = gaps[0][0]
    ends = [end for _, end in gaps if end]
    log = SyncLog
    # Never return the raw error (may contain a response from WB) to the browser.
    kind = case((log.error.in_(("page_limit", "page_position", "page_read")), log.error),
                (log.error.is_(None) | (log.error == ""), ""), else_="other")
    rows = db.execute(select(log.started_at, log.finished_at, log.status, log.events_received, kind).where(
        log.account_id == account_id, log.started_at <= now,
        func.coalesce(log.finished_at, log.started_at) >= first,
        (log.finished_at.in_(ends) | (log.status != "success") | log.finished_at.is_(None)
         | ((log.error != "") & log.error.is_not(None))),
    )).all()
    periods = local_sleep_periods()
    result = []
    for start, end in reversed(gaps):
        until = end or now
        failed = partial = unfinished = 0
        categories = set()
        recovery = []
        for began, finished, status, count, code in rows:
            began = _utc(began)
            finished = _utc(finished) if finished else None
            if finished and finished < began:
                continue
            if end and finished == end and status == "success" and not code:
                recovery.append((began, count))
                continue
            if not finished or finished > now:
                if start <= began < until:
                    unfinished += 1
            elif start < finished <= until:
                if status == "partial":
                    partial += 1
                    categories.add(code)
                elif status == "error" or code:
                    failed += 1

        notes = []
        overlap = max((min(wake, until) - max(asleep, start) for asleep, wake in periods
                       if wake <= now and wake > start and asleep < until), default=timedelta())
        if overlap >= timedelta(seconds=30):
            seconds = int(overlap.total_seconds())
            duration = f"{seconds // 3600} ч {seconds // 60 % 60} мин" if seconds >= 3600 else (
                f"{seconds // 60} мин" if seconds >= 60 else f"{seconds} с")
            notes.append(f"Часть перерыва совпала со сном этого компьютера по журналу Windows ({duration}).")
        if "page_position" in categories:
            notes.append("Не удалось перейти к следующей странице событий WB.")
        if "page_limit" in categories:
            notes.append("История загружалась частями по 20 страниц.")
        if failed or "page_read" in categories:
            notes.append("В журнале есть ошибки загрузки.")
        if not notes:
            if partial:
                notes.append("История загружена частично. Причина не установлена.")
            elif unfinished:
                notes.append("Для части проверок нет записи о завершении.")
            elif len(recovery) == 1 and (end - recovery[0][0]).total_seconds() > GAP_SECONDS:
                notes.append("Сама успешная проверка длилась больше минуты.")
            else:
                notes.append("Других попыток в журнале нет. Причина перерыва неизвестна.")
        result.append({"started_at": start.isoformat(), "ended_at": end.isoformat() if end else None,
                       "duration_seconds": (until - start).total_seconds(), "reason": " ".join(notes),
                       "failed_attempts": failed, "partial_attempts": partial, "unfinished_attempts": unfinished,
                       "recovered_events": recovery[0][1] if len(recovery) == 1 else None})
    return result


def chat_sync_metrics(db: Session, account_id: str, now: datetime) -> dict[str, Any]:
    """Count checks completed in [now - 24 h, now], including checks with no new events.

    Use the predecessor to measure the full interval crossing the left boundary.
    An unfinished interval only affects gap statistics, never the median or maximum
    between checks. A lack of history does not establish a period of downtime.
    """
    now = _utc(now)
    start = now - timedelta(days=1)
    end = SyncLog.finished_at
    confirmed = (
        SyncLog.account_id == account_id,
        SyncLog.status == "success",
        SyncLog.started_at <= end,
        end <= now,
        SyncLog.error.is_(None) | (SyncLog.error == ""),
    )
    # Both parts see the same snapshot, including during a background import.
    query = select(end).where(*confirmed, end >= start).union_all(
        select(func.max(end)).where(*confirmed, end < start)
    )
    checks = sorted({_utc(t) for t in db.scalars(query) if t is not None})
    intervals = []
    gap_count = 0
    longest = 0.0 if checks else None
    last_gap = None
    gaps = deque(maxlen=5)

    def observe_gap(before: datetime, after: datetime | None, seconds: float) -> None:
        nonlocal gap_count, longest, last_gap
        if seconds > GAP_SECONDS:
            gap_count += 1
            gaps.append((before, after))
            longest = max(longest or 0, seconds)
            last_gap = {"started_at": before.isoformat(), "ended_at": after.isoformat() if after else None,
                        "duration_seconds": seconds}

    for before, after in zip(checks, checks[1:]):
        seconds = (after - before).total_seconds()
        intervals.append(seconds)
        observe_gap(before, after, seconds)
    age = current = None
    if checks:
        age = (now - checks[-1]).total_seconds()
        current = age if age > GAP_SECONDS else 0.0
        observe_gap(checks[-1], None, age)
    return {
        "success_count": sum(t >= start for t in checks),
        "interval_count": len(intervals),
        "median_interval_seconds": median(intervals) if intervals else None,
        "max_interval_seconds": max(intervals, default=None),
        "last_success_at": checks[-1].isoformat() if checks else None,
        "age_seconds": age,
        "gap_threshold_seconds": GAP_SECONDS,
        "gap_count": gap_count,
        "current_gap_seconds": current,
        "longest_gap_seconds": longest,
        "last_gap": last_gap,
        "recent_gaps": _gap_history(db, account_id, gaps, now),
    }
