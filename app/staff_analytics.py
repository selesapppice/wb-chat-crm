"""Employee work tied to exact CRM objects and the time of a recorded action."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import User, utcnow
from .queue_analytics import QUEUE_LABELS, queue_metrics, queue_page
from .report_periods import MOSCOW, period_parameters
from .reporting import DbSession
from .staff_work import confirmed_work
from .config import get_settings
from .account_registry import analytics_account_ids


router = APIRouter()
KINDS = ("chat", "review", "question")


def _midnight(day):
    return datetime.combine(day, time.min, tzinfo=MOSCOW).astimezone(timezone.utc)


def _counts():
    return {"chat": 0, "review": 0, "question": 0, "total": 0, "covered_negative": 0,
            "chat_participations": 0, "chat_completions": 0}


def _chat_credit(events, metric, names, employee_id, employee_rows, totals, timeline, *, details):
    """Count once per employee/chat and once per department/chat, including across days."""
    grouped = defaultdict(dict)
    for item in events.values():
        uid = item["employee_id"] if item["employee_id"] in names else None
        if employee_id is not None and uid != (employee_id or None):
            continue
        grouped[item["account_id"], item["chat_id"]][uid] = item
    totals[metric] = len(grouped)
    rows = []
    for participants in grouped.values():
        for uid in participants:
            employee = employee_rows.setdefault(uid, {"employee_id": uid,
                "employee_name": names.get(uid, "Автор не установлен"), **_counts()})
            employee[metric] += 1
        item = max(participants.values(), key=lambda i: i["at"])
        stamp = item["at"]
        timeline[stamp.astimezone(MOSCOW).date().isoformat()][metric] += 1
        if details:
            ids = sorted(participants, key=lambda uid: (uid is None, uid or 0))
            labels = [names.get(uid, "Автор не установлен") for uid in ids]
            rows.append({**item, "employee_ids": ids, "employee_id": ids[0] if len(ids) == 1 else None,
                         "employee_name": ", ".join(labels), "at": stamp.isoformat()})
    return rows


def staff_metrics(db: Session, account_ids, date_from: date | None = None, date_to: date | None = None, *,
                  employee_id=None, kind=None, page=1, page_size=30, shift_from=None, shift_to=None, measure="work"):
    accounts = list(account_ids)
    start = shift_from or (_midnight(date_from) if date_from else None)
    end = shift_to or (_midnight(date_to + timedelta(days=1)) if date_to and date_to < date.max else None)
    latest, covered = {}, set()
    facts = None
    if measure in ("work", "participation", "completion"):
        facts = confirmed_work(db, accounts, start, end)
        latest, covered = facts.latest, facts.covered
    coverage, read_by, queue, selection = queue_metrics(db, accounts, start, end, utcnow(), employee_id, kind, measure)
    names = dict(db.execute(select(User.id, User.display_name)).all())
    employee_rows = {}
    totals = _counts()
    timeline = defaultdict(_counts)
    rows = []
    for key, item in latest.items():
        uid = item["employee_id"]
        if uid not in names:
            uid = None
        if (employee_id is not None and uid != (employee_id or None)) or (kind and item["kind"] != kind):
            continue
        name = names.get(uid, "Автор не установлен")
        employee = employee_rows.setdefault(uid, {"employee_id": uid, "employee_name": name, **_counts()})
        stamp = item["at"]
        for counts in (employee, totals, timeline[stamp.astimezone(MOSCOW).date().isoformat()]):
            counts[item["kind"]] += 1
            counts["total"] += 1
            counts["covered_negative"] += int(key in covered)
        rows.append({**item, "employee_id": uid, "employee_name": name, "at": stamp.isoformat(), "covered_negative": key in covered})
    if measure in ("participation", "completion"):
        rows = []
    if kind in (None, "chat"):
        if facts is not None:
            for events, metric, choice in ((facts.participations, "chat_participations", "participation"),
                                           (facts.completions, "chat_completions", "completion")):
                rows.extend(_chat_credit(events, metric, names, employee_id, employee_rows,
                                         totals, timeline, details=measure == choice))
        for uid, count in read_by.items():
            if count and (employee_id is None or (employee_id or None) == uid):
                employee_rows.setdefault(uid, {"employee_id": uid, "employee_name": names.get(uid, "Автор не установлен"),
                                                **_counts()})
    for uid, employee in employee_rows.items():
        employee["read_chats"] = read_by[uid] if kind in (None, "chat") else None
    employees = sorted(employee_rows.values(), key=lambda e: (e["employee_id"] is None, e["employee_name"].casefold(),
                                                               e["employee_id"] or 0))
    rows.sort(key=lambda i: (i["at"], i["account_id"], i["kind"], i["source_id"]), reverse=True)
    total = len(selection) if measure in QUEUE_LABELS else len(rows)
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages)
    items = (queue_page(db, queue, selection, names, employee_id, measure, page, page_size)
             if measure in QUEUE_LABELS else rows[(page-1)*page_size:page*page_size])
    return {"totals": totals, "employees": employees, "coverage": coverage, "items": items,
            "timeline": [{"date": day, **timeline[day]} for day in sorted(timeline)],
            "page": page, "pages": pages, "page_size": page_size, "total_items": total,
            "window": {"start": start.isoformat() if start else None, "end_exclusive": end.isoformat() if end else None,
                       "timezone": "Europe/Moscow"},
            "scope": "Участие засчитывается каждому сотруднику с отправленным из CRM ответом один раз за чат. "
                     "В отделе такой чат учитывается один раз по последнему ответу. Итог получает сотрудник, "
                     "вручную завершивший отчёт. При возврате в черновик итог снимается до нового завершения. "
                     "Обработанные обращения считаются по последней подтверждённой работе "
                     "в этом периоде. Основания — отправка сообщения из CRM, подтверждённый WB ответ, "
                     "содержательное изменение завершённого отчёта или завершение повторной обработки чата. "
                     "Перекрытый негатив подтверждается отчётом "
                     "по конкретному ранее негативному отзыву. Для охвата считаются уникальные чаты в локальной "
                     "непрочитанной очереди и их прочтение за период. Каждому сотруднику засчитывается "
                     "одно прочтение чата за период, если он открыл новые непрочитанные сообщения."}


@router.get("/api/workspace/analytics/staff")
def staff_report(db: DbSession, account_id: str = "all", period: Literal["all","day","week","month","custom","shift"] = "all",
                 anchor: date | None = None, date_from: date | None = None, date_to: date | None = None,
                 shift_from: datetime | None = None, shift_to: datetime | None = None,
                 employee_id: int | None = Query(None, ge=0), kind: Literal["chat","review","question"] | None = None,
                 measure: Literal["work", "unread", "read", "opening", "entered", "ending", "baseline",
                                  "repeated", "participation", "completion"] = "work",
                 page: int = Query(1, ge=1), page_size: int = Query(30, ge=1, le=200)):
    if measure != "work" and kind not in (None, "chat"):
        raise HTTPException(422, "Этот показатель относится к чатам")
    accounts = analytics_account_ids(db, account_id, get_settings().active_account_ids)
    start = end = None
    if period == "shift":
        if not shift_from or not shift_to:
            raise HTTPException(422, "Задайте начало и конец смены")
        start, end = [t.replace(tzinfo=t.tzinfo or MOSCOW).astimezone(timezone.utc) for t in (shift_from, shift_to)]
        if start >= end:
            raise HTTPException(422, "Окончание смены должно быть позже начала")
    elif period != "all":
        selected = period_parameters(account_id, period, anchor, date_from, date_to, "", "")
        date_from, date_to = selected.start, selected.end
    else:
        date_from = date_to = None
    return staff_metrics(db, accounts, date_from, date_to, employee_id=employee_id, kind=kind, page=page,
                         page_size=page_size, shift_from=start, shift_to=end, measure=measure)
