"""Manager export of the same cabinet overview and drill-down used on screen."""
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select

from . import analytics_overview as analytics
from .account_registry import analytics_account_ids, analytics_scope_label
from .analytics_calendar import MOSCOW
from .models import Account
from .report_export import _local_read
from .report_periods import _start_consistent_read
from .workspace_modules import DbSession, _analytics_scope
from .xlsx_export import Column, Sheet, make_xlsx

router = APIRouter()
MAX_ROWS = 100_000
LABELS = {
    "reviews": "Поступило отзывов", "review_supplements": "Дополнений", "average": "Средняя оценка",
    "rated": "С оценкой", "review_answered": "Отзывы с ответом", "review_unanswered": "Отзывы без ответа",
    "review_rating_only": "Только оценка без ответа", "review_unknown": "Ответ на отзыв не определён",
    "hidden": "Временно скрыты", "removed": "Удалены или сняты с публикации",
    "answer_pct": "Отзывы с ответом, %", "unanswered_pct": "Отзывы без ответа, %",
    "questions": "Поступило вопросов", "question_answered": "Вопросы с ответом",
    "question_unanswered": "Вопросы без ответа", "question_unknown": "Ответ на вопрос не определён",
    "question_pct": "Вопросы с ответом, %", "complaints": "Отзывов с жалобой",
    "complaint_approved": "Жалобы одобрены", "complaint_rejected": "Жалобы отклонены",
    "complaint_pending": "Жалобы на рассмотрении", "complaint_other": "Другой статус жалобы",
    "approval_pct": "Одобрено из рассмотренных жалоб, %", "claims": "Поступило заявок",
    "claim_approved": "Заявки одобрены", "claim_rejected": "Заявки отклонены",
    "claim_no_decision": "Решение по заявке не подтверждено", "orders": "Загружено заказов",
    "orders_with_claim": "Заказов со связанной заявкой", "orders_returned": "Возвращённые заказы",
    "history_returns": "Возвраты по дате события", "buyouts": "Подтверждённые выкупы",
    "buyouts_returned": "Вернули из выкупленных", "return_rate_pct": "Доля возвратов от выкупов, %",
    "orders_claim_pct": "Доля заказов с заявкой, %", "returned_orders_pct": "Доля возвращённых заказов, %",
    **{f"stars_{n}": f"Оценка {n}" for n in range(1, 6)},
}
NOTE = ("По сохранённым данным CRM. Исходный отзыв и подтверждённое дополнение считаются одним отзывом "
        "по дате исходного; дополнения — отдельно по своей дате. Ответы, оценки и статусы отражают "
        "последнее известное состояние. Отсутствие данных не означает нулевой показатель WB.")


def _number(value):
    return Decimal(str(value)) if value is not None else None


def _workbook(data, details, metric, scope):
    if details["total"] > MAX_ROWS:
        raise HTTPException(413, "Для выгрузки более 100 000 записей уточните период или кабинет.")
    if len(details["items"]) != details["total"]:
        raise HTTPException(409, "Получена только часть записей. Повторите выгрузку.")
    columns = (Column("Показатель", 48), Column("Значение", 22, "decimal"))
    summary = Sheet("Сводка", columns,
                    tuple((LABELS.get(k, k), _number(v)) for k, v in data["values"].items()), NOTE, scope)
    timeline = Sheet("Динамика", (Column("Начало интервала, МСК", 25, "date"), *columns),
                     tuple((point["date"], LABELS.get(metric, metric), _number(point["values"].get(metric)))
                           for point in data["timeline"]),
                     "Группировка: " + {"day": "день", "week": "неделя", "month": "месяц", "year": "год"}[data["interval"]], scope)
    record_note = ("Для доли здесь записи числителя; для средней оценки — отзывы с оценкой. "
                   "Выгружены все записи выбранного показателя, независимо от страницы на экране.")
    records = Sheet("Исходные записи", (Column("Кабинет", 30), Column("ID WB", 36), Column("Дата WB, МСК", 20, "date"),
                                      Column("Артикул WB", 22), Column("Подтверждённые сведения", 55)),
                    tuple((r["account"], r["source_id"], r["date"], r["article"], r["detail"]) for r in details["items"]),
                    record_note, scope + " · " + LABELS.get(metric, metric))
    return make_xlsx((summary, timeline, records))


@router.get("/api/workspace/analytics/overview.xlsx")
def overview_excel(request: Request, db: DbSession, account_id: str = "all", metric: str = "reviews",
                   period: Literal["all", "day", "week", "month", "custom"] = "all",
                   anchor: date | None = None, date_from: date | None = None, date_to: date | None = None):
    _local_read(request)
    actor = getattr(request.state, "auth_user", None)
    if actor is None:
        raise HTTPException(401, "login_required")
    if not actor.can("exports"):
        raise HTTPException(403, "Нет права «Выгрузки в Excel»")
    if metric not in analytics.ALLOWED:
        raise HTTPException(422, "Неизвестный показатель")
    _start_consistent_read(db)
    accounts = _analytics_scope(db, account_id)
    window = analytics.overview_window(period, anchor or datetime.now(MOSCOW).date(), date_from, date_to)
    data = analytics.overview(db, accounts, window)
    details = analytics.overview_records(db, accounts, window, metric, 1, MAX_ROWS)
    names = dict(db.execute(select(Account.id, Account.name).where(Account.id.in_(accounts))).all())
    span = f"{window.start:%d.%m.%Y} — {window.end:%d.%m.%Y}" if window.start else "За всё время"
    scope = f"{analytics_scope_label(account_id, names, 'Все включённые кабинеты')} · {span} · Сформировано {data['as_of']}"
    return Response(_workbook(data, details, metric, scope),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="wb-crm-overview-{datetime.now(MOSCOW):%Y%m%d}.xlsx"',
                             "Cache-Control": "no-store, max-age=0"})


NEGATIVE_GROUPS = {"all": "Поступивший негатив", "handled": "Отработанный негатив",
                   "covered": "Подтверждённые результаты", "remaining": "Осталось из поступившего"}
NEGATIVE_METRICS = {"all": "Поступило за период", "handled": "Отработано за период",
                    "covered": "Подтверждено результатов за период", "remaining": "Осталось из поступившего",
                    "incoming_covered": "Подтверждены результаты по поступившим в периоде",
                    "undated_outcomes": "Результаты без подтверждённой даты",
                    "percent": "Доля результатов среди поступивших за период, %"}
NEGATIVE_NOTE = ("Результаты учитываются по дате подтверждения, включая отзывы прошлых периодов. "
                 "Поступивший негатив и остаток отбираются по дате негатива. Это разные выборки: "
                 "количество результатов не вычитается из количества поступивших. "
                 "Каждый подтверждённо связанный отзыв учитывается один раз.")


@router.get("/api/workspace/analytics/negative.xlsx")
def negative_excel(request: Request, db: DbSession, account_id: str = "all",
                   group: Literal["all", "handled", "covered", "remaining"] = "covered",
                   period: Literal["all", "day", "week", "month", "custom"] = "all",
                   anchor: date | None = None, date_from: date | None = None, date_to: date | None = None):
    _local_read(request)
    actor = getattr(request.state, "auth_user", None)
    if actor is None:
        raise HTTPException(401, "login_required")
    if not actor.can("exports"):
        raise HTTPException(403, "Нет права «Выгрузки в Excel»")
    _start_consistent_read(db)
    accounts = analytics_account_ids(db, account_id)
    window = analytics.overview_window(period, anchor or datetime.now(MOSCOW).date(), date_from, date_to)
    from .reporting import _report_summary
    data = _report_summary(db, account_id, window.start, window.end,
                           negative_group=group, negative_page=1, export_size=MAX_ROWS)
    details = data["negative_records"]
    total = details["total"]
    if total > MAX_ROWS:
        raise HTTPException(413, "Для выгрузки более 100 000 записей уточните период или кабинет.")
    items = details["items"]
    if len(items) != total or len({(r["account_id"], r["feedback_id"]) for r in items}) != total:
        raise HTTPException(409, "Получена только часть записей или повторные записи. Повторите выгрузку.")
    names = dict(db.execute(select(Account.id, Account.name).where(Account.id.in_(accounts))).all())
    span = f"{window.start:%d.%m.%Y} — {window.end:%d.%m.%Y}" if window.start else "За всё время"
    scope = f"{analytics_scope_label(account_id, names, 'Все включённые кабинеты')} · {span} · МСК"
    summary = Sheet("Сводка негатива", (Column("Показатель", 65), Column("Значение", 22, "decimal")),
                    tuple((label, _number(data["negative_summary"].get(code))) for code, label in NEGATIVE_METRICS.items()),
                    NEGATIVE_NOTE, scope)
    methods = Sheet("Способы работы", (Column("Способ", 40), Column("Результатов в отчётах", 28, "integer"),
                                      Column("Подтверждено по негативу", 30, "integer")),
                    tuple((r["label"], r["reported"], r["covered_count"]) for r in data["negative_outcomes"]),
                    "Несколько способов по одному отзыву не увеличивают общий итог. Последний результат определяет способ.", scope)
    records = Sheet("Исходные записи", (Column("Кабинет", 30), Column("ID отзыва WB", 36), Column("Артикул WB", 22),
                        Column("Дата результата, МСК" if group in {"covered", "handled"} else "Дата негатива, МСК", 25, "date"),
                        Column("Результат", 35), Column("Засчитан итог", 20), Column("Исходная оценка", 20, "integer"),
                        Column("Текущая оценка", 20, "integer"), Column("Статус WB", 32)),
                    tuple((names.get(r["account_id"], r["account_id"]), r["feedback_id"], r["article"],
                           date.fromisoformat(r["day"]) if r["day"] else None, r["outcome_label"],
                           "Да" if r["counts_as_final"] else "Нет", r["rating"], r["current_rating"], r["wb_status"])
                          for r in items),
                    "Выгружены все записи выбранной группы. Пустая дата означает отсутствие подтверждённой даты.",
                    scope + " · " + NEGATIVE_GROUPS[group])
    return Response(make_xlsx((summary, methods, records)),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="wb-crm-negative-{datetime.now(MOSCOW):%Y%m%d}.xlsx"',
                             "Cache-Control": "no-store, max-age=0"})
