"""Live period summaries of local reports and dated, non-voided operations."""
from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .analytics_calendar import MOSCOW
from .config import get_settings
from .account_registry import enabled_account_filter
from .daily_reports import daily_view
from .period_comparison_export import comparison_sheets
from .models import Account, Chat, ManagerReport, ManagerReportOperation, ReportPeriodNote, utcnow
from .report_export import _local_read
from .report_operations import RETURN_TYPES
from .report_attribution import ATTRIBUTION_NOTE, ReportAttribution
from .reporting import DbSession, _actor, _local_write
from .xlsx_export import Column, Sheet, make_xlsx


router = APIRouter()
METRICS = ("reports", "completed", "drafts", "operations", "amount_kopecks",
           "refund_amount_kopecks", "expense_amount_kopecks")


@dataclass(frozen=True)
class Period:
    start: date
    end: date
    account: str
    employee: str
    article: str


def period_parameters(account_id: str = "all", period: Literal["day", "week", "month", "custom"] = "day",
                      anchor: date | None = None, date_from: date | None = None, date_to: date | None = None,
                      employee: str = Query("", max_length=120), article: str = Query("", max_length=80)) -> Period:
    day = anchor or datetime.now(MOSCOW).date()
    start = end = day
    if period == "week":
        start = day - timedelta(days=day.weekday())
        end = date.fromordinal(min(date.max.toordinal(), start.toordinal() + 6))
    elif period == "month":
        start = day.replace(day=1)
        end = day.replace(day=monthrange(day.year, day.month)[1])
    elif period == "custom":
        if not date_from or not date_to or date_from > date_to:
            raise HTTPException(422, "Задайте начало и конец периода в календарном порядке")
        start, end = date_from, date_to
    return Period(start, end, account_id, employee.strip(), article.strip())


SelectedPeriod = Annotated[Period, Depends(period_parameters)]


def _personal_scope(scope: Period, actor):
    return replace(scope, employee=f"#{actor.id}") if actor and not actor.can("reports.all") else scope


def _accounts(db: Session, scope: Period):
    query = select(Account.id, Account.name).where(
        enabled_account_filter(get_settings().active_account_ids),
    )
    if scope.account != "all":
        query = query.where(Account.id == scope.account)
    accounts = dict(db.execute(query.order_by(Account.name)).all())
    if scope.account != "all" and not accounts:
        raise HTTPException(404, "Кабинет не найден")
    return accounts


def _rollup(db: Session, scope: Period, accounts, *, include_facts=False, work_details=None, credit=None):
    report, op = ManagerReport, ManagerReportOperation
    if credit is None:
        credit = ReportAttribution(db, accounts, scope.end)
    sku = func.coalesce(func.nullif(report.nm_id, ""), Chat.article, "").label("article")
    base = select(report.id, report.account_id, report.chat_id, report.status, report.author_user_id,
                  report.report_date, sku).join_from(report, Chat, (Chat.id == report.chat_id)
                  & (Chat.account_id == report.account_id)).where(report.account_id.in_(accounts))
    base = base.where(report.excluded_from_statistics.is_(False))
    if not get_settings().demo_mode:
        base = base.where(Chat.is_demo.is_(False))
    if scope.article:
        base = base.where(sku == scope.article)

    totals = dict.fromkeys(METRICS, 0)
    by_account = {key: {"account_id": key, **dict.fromkeys(METRICS, 0)} for key in accounts}
    by_employee, by_product, by_day, facts = {}, {}, {}, {}

    def add(cabinet, uid, article, day, amounts):
        name = credit.name(uid)
        employee = by_employee.setdefault((cabinet, uid), {"account_id": cabinet, "employee_id": uid,
                                          "employee": name, **dict.fromkeys(METRICS, 0)})
        product = by_product.setdefault((cabinet, article), {"account_id": cabinet, "article": article,
                                          **dict.fromkeys(METRICS, 0)})
        date_row = by_day.setdefault(day, {"date": day, **dict.fromkeys(METRICS, 0)})
        groups = [totals, by_account[cabinet], employee, product, date_row]
        if include_facts:
            groups.append(facts.setdefault((cabinet, uid, article, day), {"account_id": cabinet, "employee_id": uid,
                "employee": name, "employee_name": credit.names.get(uid), "article": article,
                "date": day, **dict.fromkeys(METRICS, 0)}))
        for group in groups:
            for field, value in amounts.items():
                group[field] += value

    for row in db.execute(base.where(report.report_date.between(scope.start, scope.end))):
        uid = credit.report_worker(row)
        if credit.matches(uid, scope.employee):
            status = credit.status(row)
            add(row.account_id, uid, row.article, row.report_date, {"reports": 1,
                "completed": int(status == "complete"), "drafts": int(status == "draft")})

    operations = base.join_from(report, op, (op.report_id == report.id) & (op.account_id == report.account_id)
        ).with_only_columns(report.account_id, sku, op.id, op.operation_date, op.amount_kopecks, op.operation_type).where(
            op.voided_at.is_(None), op.operation_date.is_(None) | op.operation_date.between(scope.start, scope.end))
    undated = 0
    for row in db.execute(operations):
        uid = credit.operation_authors.get(row.id)
        if not credit.matches(uid, scope.employee):
            continue
        if row.operation_date is None:
            undated += 1
        else:
            category = "refund_amount_kopecks" if row.operation_type in RETURN_TYPES else "expense_amount_kopecks"
            add(row.account_id, uid, row.article, row.operation_date,
                {"operations": 1, "amount_kopecks": row.amount_kopecks, category: row.amount_kopecks})
    result = {"date_from": scope.start, "date_to": scope.end, "totals": totals,
              "work_in_period": credit.period_work(scope.start, scope.employee, scope.article, details=work_details),
              "by_account": list(by_account.values()),
              "by_employee": sorted(by_employee.values(), key=lambda r: (r["account_id"], r["employee"], r["employee_id"] or 0)),
              "by_product": [by_product[k] for k in sorted(by_product)],
              "by_day": [by_day[k] for k in sorted(by_day)],
              "undated_operations": undated}
    if include_facts:
        result["facts"] = sorted(facts.values(), key=lambda r: (r["date"], r["account_id"], r["employee_id"] or 0, r["article"]))
    return result


def _note_fields(scope: Period):
    return dict(start_date=scope.start, end_date=scope.end, account_scope=scope.account,
                employee_filter=scope.employee, article_filter=scope.article)


def _notes(db, scope):
    return db.scalars(select(ReportPeriodNote).filter_by(**_note_fields(scope)).order_by(
        ReportPeriodNote.updated_at, ReportPeriodNote.id,
    )).all()


def _note_payload(note):
    updated = note.updated_at
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    return {"author": note.author_name, "text": note.text, "updated_at": updated, "version": note.version}


def _start_consistent_read(db: Session):
    # sqlite3 in legacy transaction mode doesn't start a read transaction on SELECT.
    # The live rows and saved days must share one view even if an edit commits mid-export.
    connection = db.connection()
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN")


@router.get("/api/report-period")
def period_summary(request: Request, db: DbSession, scope: SelectedPeriod):
    actor = _actor(request, db)
    scope = _personal_scope(scope, actor)
    _start_consistent_read(db)
    accounts = _accounts(db, scope)
    credit = ReportAttribution(db, accounts, scope.end)
    data = _rollup(db, scope, accounts, credit=credit)
    notes = [note for note in _notes(db, scope) if actor is None or actor.can("reports.all") or note.author_id == actor.id]
    mine = next((note for note in notes if actor and note.author_id == actor.id), None)
    return {**data, "attribution_note": ATTRIBUTION_NOTE, "notes": [_note_payload(note) for note in notes if note.text and (actor is None or actor.can("reports.all") or note.author_id == actor.id)],
            "my_note": _note_payload(mine) if mine else {"text": "", "version": 0},
            "can_add_note": actor is not None and not actor.can("read_only"),
            "daily": daily_view(db, scope, actor, METRICS, accounts, credit, data["by_day"])}


class NoteBody(BaseModel):
    text: str = Field(max_length=4000)
    version: int = Field(ge=0)


@router.put("/api/report-period/note")
def save_period_note(request: Request, db: DbSession, scope: SelectedPeriod, body: NoteBody):
    _local_write(request)
    actor = _actor(request, db)
    if actor is None:
        raise HTTPException(403, "Войдите под своей учётной записью для дополнения сводки")
    scope = _personal_scope(scope, actor)
    _accounts(db, scope)
    key = {**_note_fields(scope), "author_id": actor.id}
    query = select(ReportPeriodNote).filter_by(**key)
    current = db.scalar(query)
    text = body.text.strip()
    if current and current.text == text:
        return _note_payload(current)
    if current is None and not text and body.version == 0:
        return {"text": "", "version": 0, "updated_at": None}
    conflict = "Дополнение изменилось в другом окне. Обновите сводку перед сохранением."
    if current is None:
        if body.version != 0:
            raise HTTPException(409, conflict)
        db.add(ReportPeriodNote(**key, author_name=actor.display_name, text=text))
    else:
        saved = db.execute(update(ReportPeriodNote).where(
            ReportPeriodNote.id == current.id, ReportPeriodNote.version == body.version,
        ).values(text=text, version=body.version + 1, updated_at=utcnow(), author_name=actor.display_name))
        if not saved.rowcount:
            db.rollback()
            raise HTTPException(409, conflict)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        current = db.scalar(query)
        if current is None or current.text != text:
            raise HTTPException(409, conflict) from None
    return _note_payload(db.scalars(query.execution_options(populate_existing=True)).one())


@router.get("/api/report-period.xlsx")
def period_excel(request: Request, db: DbSession, scope: SelectedPeriod):
    actor = _actor(request, db)
    if actor is not None and not actor.can("exports"):
        raise HTTPException(403, "Нет права на выгрузку")
    _local_read(request)
    actor = _actor(request, db)
    scope = _personal_scope(scope, actor)
    _start_consistent_read(db)
    accounts = _accounts(db, scope)
    credit = ReportAttribution(db, accounts, scope.end)
    work_details = []
    data = _rollup(db, scope, accounts, work_details=work_details, credit=credit)
    daily = daily_view(db, scope, actor, METRICS, accounts, credit, data["by_day"])
    description = [f"{scope.start:%d.%m.%Y} — {scope.end:%d.%m.%Y}", accounts.get(scope.account, "Все кабинеты")]
    if scope.employee:
        description.append(f"Сотрудник: {scope.employee}")
    if scope.article:
        description.append(f"Артикул WB: {scope.article}")
    caption = " · ".join(description)
    notice = ("Отчёты по дате записи, действующие операции по фактической дате. "
              f"Операций без даты вне расчёта: {data['undated_operations']}. " + ATTRIBUTION_NOTE)
    metric_columns = (
        Column("Отчёты", 16, "integer"), Column("Завершённые", 18, "integer"),
        Column("Черновики", 16, "integer"), Column("Операции", 16, "integer"),
        Column("Сумма операций, ₽", 25, "money"), Column("Возвраты покупателям, ₽", 30, "money"),
        Column("Расходы на решение проблем, ₽", 35, "money"),
    )
    account_column = Column("Кабинет", 32)
    groups = (
        ("Сводка", (Column("Показатели", 25),), ("total_label",), [{"total_label": "Итого", **data["totals"]}]),
        ("По кабинетам", (account_column,), ("account_id",), data["by_account"]),
        ("По сотрудникам", (account_column, Column("Сотрудник", 28)), ("account_id", "employee"), data["by_employee"]),
        ("По товарам", (account_column, Column("Артикул WB", 22)), ("account_id", "article"), data["by_product"]),
        ("По дням", (Column("Дата", 18, "date"),), ("date",), data["by_day"]),
    )
    sheets = []
    for title, columns, keys, rows in groups:
        if len(rows) > 100_000:
            raise HTTPException(413, "Слишком много строк для одного листа. Уточните период или кабинет.")
        values = []
        for row in rows:
            dimensions = (accounts[row[key]] if key == "account_id" else row[key] for key in keys)
            values.append((*dimensions, *(row[key] for key in METRICS)))
        sheets.append(Sheet(title, columns + metric_columns, tuple(values), notice, caption))
    if len(work_details) > 100_000:
        raise HTTPException(413, "Слишком много действий для одного листа. Уточните период или кабинет.")
    work = data["work_in_period"]
    labels = {"completed_later": "Завершён отчёт прошлого дня", "follow_ups": "Завершена повторная обработка"}
    details = tuple((action.at.astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M:%S"), labels[action.kind],
                     accounts[action.account_id], name, action.article, str(action.report_id), action.report_date)
                    for action, name in sorted(work_details, key=lambda pair: pair[0].at))
    sheets.append(Sheet("Работа по прежним обращениям", (
        Column("Время действия, МСК", 26), Column("Действие", 37), Column("Кабинет", 30),
        Column("Сотрудник", 30), Column("Артикул WB", 22), Column("ID отчёта", 16),
        Column("Дата отчёта", 18, "date")), details,
        f"Завершений отчётов прошлых дней — {work['completed_later']}. Повторных обработок — {work['follow_ups']}. "
        "Действия учитываются по времени выполнения и не увеличивают число отчётов или сумму операций.", caption))
    sheets.extend(comparison_sheets(daily["comparison"], caption))
    notes = [_note_payload(note) for note in _notes(db, scope) if note.text and (actor is None or actor.can("reports.all") or note.author_id == actor.id)]
    if notes:
        sheets.append(Sheet("Дополнения", (
            Column("Сотрудник", 32), Column("Изменено, МСК", 26), Column("Дополнение к сводке", 88)),
            tuple((n["author"], n["updated_at"].astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M"), n["text"])
                  for n in notes),
            "Сохранённые дополнения для выбранного периода и фильтров. На суммы операций не влияют.", caption))
    return Response(
        make_xlsx(tuple(sheets)),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="wb-crm-{scope.start}-{scope.end}.xlsx"',
                 "Cache-Control": "no-store, max-age=0"},
    )
