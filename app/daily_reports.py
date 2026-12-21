"""Scheduled local snapshots of the same facts used in the live report summary."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .analytics_calendar import MOSCOW
from .models import DailyReportSchedule, DailyReportSnapshot, ManagerReport, ManagerReportRevision, utcnow
from .reporting import DbSession, _actor, _local_write
from .user_auth import owner_admin


router = APIRouter()
logger = logging.getLogger(__name__)
DAY = timedelta(days=1)
SPLIT = ("refund_amount_kopecks", "expense_amount_kopecks")


def _utc(stamp: datetime) -> datetime:
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)


class ScheduleBody(BaseModel):
    enabled: bool
    local_time: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    timezone_name: str = Field(min_length=1, max_length=80)
    version: int = Field(ge=0)


def schedule_view(schedule: DailyReportSchedule | None) -> dict:
    if schedule is None:
        return {"enabled": False, "local_time": None, "timezone_name": "Europe/Moscow", "version": 0}
    return {"enabled": schedule.enabled, "local_time": schedule.local_time,
            "timezone_name": schedule.timezone_name, "version": schedule.version}


@router.put("/api/report-period/schedule")
def save_schedule(body: ScheduleBody, request: Request, db: DbSession):
    _local_write(request)
    actor = _actor(request, db)
    if not owner_admin(actor):
        raise HTTPException(403, "Расписание может менять владелец CRM.")
    try:
        zone = ZoneInfo(body.timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(422, "Часовой пояс не найден.") from None
    current = db.get(DailyReportSchedule, 1)
    values = {"enabled": body.enabled, "local_time": body.local_time, "timezone_name": zone.key}
    conflict = "Расписание уже изменилось. Откройте сводку заново."
    if current and all(getattr(current, key) == value for key, value in values.items()):
        return schedule_view(current)
    if body.version != (current.version if current else 0):
        raise HTTPException(409, conflict)
    yesterday = _utc(utcnow()).astimezone(MOSCOW).date() - DAY
    if current is None:
        db.add(DailyReportSchedule(id=1, **values, next_day=yesterday, version=1))
    else:
        # A pause is intentional; do not generate days for the paused interval.
        if body.enabled and not current.enabled:
            values["next_day"] = yesterday
        changed = db.execute(update(DailyReportSchedule).where(
            DailyReportSchedule.id == 1, DailyReportSchedule.version == body.version,
        ).values(**values, version=body.version + 1))
        if changed.rowcount != 1:
            db.rollback()
            raise HTTPException(409, conflict)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, conflict) from None
    return schedule_view(db.get(DailyReportSchedule, 1, populate_existing=True))


def _scheduled_for(day, clock, zone):
    """The first scheduled instant after the Moscow reporting day closes."""
    boundary = datetime.combine(day + DAY, time.min, tzinfo=MOSCOW).astimezone(timezone.utc)
    local_day = boundary.astimezone(zone).date()
    # Compare physical instants around DST changes, including a repeated hour.
    for offset in range(3):
        wall = datetime.combine(local_day + offset * DAY, time.fromisoformat(clock), tzinfo=zone)
        options = sorted({wall.replace(fold=fold).astimezone(timezone.utc) for fold in (0, 1)})
        for candidate in options:
            if candidate >= boundary and candidate.astimezone(zone).replace(tzinfo=None) >= wall.replace(tzinfo=None):
                return candidate
    raise ValueError("Не удалось определить время формирования отчёта")


def generate_due(db: Session, now: datetime) -> bool:
    from .report_periods import Period, _accounts, _rollup

    schedule = db.get(DailyReportSchedule, 1, populate_existing=True)
    if not schedule or not schedule.enabled:
        return False
    day = schedule.next_day
    zone = ZoneInfo(schedule.timezone_name)
    due = _scheduled_for(day, schedule.local_time, zone)
    if due > _utc(now):
        return False
    # Reserve the date in the same transaction as the snapshot. A concurrent
    # worker or schedule edit must never advance the cursor without a saved day.
    advanced = db.execute(update(DailyReportSchedule).where(
        DailyReportSchedule.id == 1, DailyReportSchedule.next_day == day,
        DailyReportSchedule.version == schedule.version, DailyReportSchedule.enabled.is_(True),
    ).values(next_day=day + DAY).execution_options(synchronize_session=False))
    if advanced.rowcount != 1:
        db.rollback()
        return False
    if db.get(DailyReportSnapshot, day) is None:
        scope = Period(day, day, "all", "", "")
        accounts = _accounts(db, scope)
        result = _rollup(db, scope, accounts, include_facts=True)
        # Preserve the scope even on days without a single operation or report.
        payload = {"version": 3, "accounts": sorted(accounts), "facts": result["facts"]}
        db.add(DailyReportSnapshot(day=day, scheduled_for=due, generated_at=now, timezone_name=zone.key,
                                   facts_json=json.dumps(payload, default=date.isoformat, ensure_ascii=False)))
    db.commit()
    return True


def _catch_up(sessions):
    for _ in range(7):
        with sessions() as db:
            if not generate_due(db, utcnow()):
                break


async def daily_report_loop(sessions):
    while True:
        try:
            await asyncio.to_thread(_catch_up, sessions)
        except Exception:
            logger.exception("Не удалось сформировать ежедневную сводку CRM")
        await asyncio.sleep(60)


def _snapshot_totals(snapshot, scope, accounts, metrics, credit):
    """Never treat an uncollected cabinet as a zero day, including in legacy lists."""
    data = json.loads(snapshot.facts_json)
    if isinstance(data, list):
        rows = data
        covered = {row["account_id"] for row in rows}
    elif isinstance(data, dict) and data.get("version") in (2, 3):
        rows = data["facts"]
        if not isinstance(data["accounts"], list) or not isinstance(rows, list):
            raise ValueError("Invalid snapshot structure")
        covered = set(data["accounts"])
    else:
        raise ValueError("Unsupported snapshot")
    if not accounts or not set(accounts).issubset(covered):
        return None, "В сохранённом итоге нет подтверждения по всем выбранным кабинетам."
    # Old snapshots did not retain operation types. Today's edited rows
    # cannot reconstruct that split at the time the original day was closed.
    legacy = not isinstance(data, dict) or data["version"] < 3
    recorded = tuple(k for k in metrics if not legacy or k not in SPLIT)
    totals = {k: 0 if k in recorded else None for k in metrics}
    seen = set()
    for row in rows:
        if row["account_id"] not in accounts:
            continue
        uid = row["employee_id"]
        if ((uid is not None and type(uid) is not int) or not isinstance(row["article"], str)
                or row["date"] != snapshot.day.isoformat()
                or any(type(row[key]) is not int or row[key] < 0 for key in recorded)
                or (not legacy and sum(row[key] for key in SPLIT) != row["amount_kopecks"])
                or row["completed"] + row["drafts"] != row["reports"]):
            raise ValueError("Invalid daily fact")
        identity = (row["account_id"], uid, row["article"])
        if identity in seen:
            raise ValueError("Repeated daily fact")
        seen.add(identity)
        # The same staff ID can have a new display name since the snapshot.
        if not credit.matches(uid, scope.employee) or (scope.article and row["article"] != scope.article):
            continue
        for key in recorded:
            totals[key] += row[key]
    return totals, None


def _has_exclusion_change_since(db, snapshot, accounts):
    revision, report = ManagerReportRevision, ManagerReport
    query = select(revision.id).join(
        report, (report.id == revision.report_id) & (report.account_id == revision.account_id),
    ).where(
        revision.event == "report_statistics_exclusion_changed",
        revision.created_at > snapshot.generated_at,
        report.account_id.in_(accounts),
    ).limit(1)
    return db.scalar(query) is not None


def _comparison(db, scope, accounts, metrics, credit, by_day):
    """Compare only the intersection. Current values come from the selected period's own rows."""
    current_days = {row["date"]: row for row in by_day}
    rows = []
    saved_sum, current_sum = (dict.fromkeys(metrics, 0) for _ in range(2))
    compared = changed = 0
    query = select(DailyReportSnapshot).where(
        DailyReportSnapshot.day.between(scope.start, scope.end)
    ).order_by(DailyReportSnapshot.day).execution_options(yield_per=32)
    for item in db.scalars(query):
        row = {"day": item.day, "scheduled_for": _utc(item.scheduled_for),
               "generated_at": _utc(item.generated_at), "timezone_name": item.timezone_name,
               "saved": None, "current": None, "delta": None, "changed": None, "reason": None}
        rows.append(row)
        try:
            ZoneInfo(item.timezone_name)
            if _has_exclusion_change_since(db, item, accounts):
                row["reason"] = "После сохранения итога менялось исключение отчёта. День нельзя надёжно сравнить."
                continue
            saved, row["reason"] = _snapshot_totals(item, scope, accounts, metrics, credit)
        except (ValueError, TypeError, KeyError, ZoneInfoNotFoundError, RecursionError):
            row["reason"] = "Не удалось проверить сохранённый итог. День исключён из сверки."
            continue
        if saved is None:
            continue
        amounts = current_days.get(item.day, {})
        current = {key: amounts.get(key, 0) for key in metrics}
        delta = {key: current[key] - saved[key] if saved[key] is not None else None for key in metrics}
        row.update(saved=saved, current=current, delta=delta, changed=any(delta.values()))
        compared += 1
        changed += int(row["changed"])
        for key in metrics:
            if saved[key] is None:
                saved_sum[key] = None
            elif saved_sum[key] is not None:
                saved_sum[key] += saved[key]
            current_sum[key] += current[key]
    return {"days_total": (scope.end - scope.start).days + 1, "days_saved": len(rows),
            "days_compared": compared, "days_changed": changed, "days_unavailable": len(rows) - compared,
            "saved": saved_sum if compared else None, "current": current_sum if compared else None,
            "delta": {key: current_sum[key] - saved_sum[key] if saved_sum[key] is not None else None
                      for key in metrics} if compared else None,
            "days": rows}


def daily_view(db: Session, scope, actor, metrics, accounts, credit, by_day) -> dict:
    schedule = db.get(DailyReportSchedule, 1)
    latest = db.scalar(select(func.max(DailyReportSnapshot.day)))
    comparison = _comparison(db, scope, accounts, metrics, credit, by_day)
    result = {"schedule": schedule_view(schedule), "can_set_schedule": owner_admin(actor),
              "latest_day": latest, "snapshot": None, "comparison": comparison}
    if scope.start == scope.end and comparison["days_compared"]:
        row = comparison["days"][0]
        result["snapshot"] = {k: row[k] for k in ("day", "scheduled_for", "generated_at", "timezone_name")}
        result["snapshot"]["totals"] = row["saved"]
    return result
