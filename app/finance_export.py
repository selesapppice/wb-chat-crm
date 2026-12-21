"""Manager-only workbook backed by the same selection as the finance screen."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy import select

from .account_registry import analytics_account_ids, analytics_scope_label
from .analytics_calendar import MOSCOW
from .finance_analytics import Group, Period, finance_analytics
from .models import Account
from .report_export import _local_read
from .report_operations import OPERATION_LABELS
from .report_periods import _start_consistent_read, period_parameters
from .reporting import DbSession
from .xlsx_export import Column, Sheet, make_xlsx


router = APIRouter()
GROUPS = {
    "all": "Все операции", "returns": "Возвраты", "expenses": "Расходы на решение проблем",
    "duplicates": "Возможные дубли", "unmatched": "Без подтверждённой связи",
    "wb_history": "Возвраты по отчёту WB",
    "wb_sales": "Возвраты в отчёте о реализации WB",
    "undated": "Без даты", "claims_without_payment": "Заявки без связанной выплаты",
}
ACCOUNT = Column("Кабинет", 30)
ARTICLE = Column("Артикул WB", 20)
COUNT = Column("Количество", 18, "integer")
AMOUNT = Column("Сумма, ₽", 20, "money")
CLAIM = Column("Номер заявки WB", 28)
ISSUES = Column("Что проверить", 60)


def _day(row):
    return date.fromisoformat(row["day"]) if row.get("day") else "Дата неизвестна"


def _decimal(value):
    try:
        number = Decimal(value) if value is not None else None
        return number if number is not None and number.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _workbook(data, names, scope, operation_type):
    group = data["group"]
    details = data["items"]
    if max(data["total"], len(details), len(data["products"]), len(data["channels"])) > 100_000:
        raise HTTPException(413, "Для выгрузки более 100 000 строк уточните период или кабинет.")
    if len(details) != data["total"]:
        raise HTTPException(409, "Получена только часть записей. Обновите сводку и повторите выгрузку.")
    totals = data["totals"]
    has_entries = totals["count"] > 0
    summary = Sheet("Сводка", (Column("Показатель", 47), COUNT, AMOUNT, Column("Среднее, ₽", 20, "money")), (
        ("Все операции", totals["count"], totals["amount_kopecks"] if has_entries else None, None),
        ("Вернули покупателям", totals["return_count"], totals["return_amount_kopecks"] if has_entries else None, totals["return_average_kopecks"]),
        ("Расходы на решение проблем", totals["expense_count"], totals["expense_amount_kopecks"] if has_entries else None, None),
        ("Возможные дубли", totals["duplicate_count"], None, None),
        ("Без подтверждённой связи", totals["unmatched_count"], None, None),
        ("Операции без даты", totals["undated_count"], None, None),
        ("Заявки без связанной выплаты", totals["claims_without_payment"], None, None),
        ("Возвраты по отчёту WB", totals["wb_history_count"], None, None),
        ("Возвраты в отчёте о реализации WB", totals["wb_sales_count"], None, None),
    ), "Возможные дубли не вычтены. Выбор группы и вида операции влияет только на лист с подробными записями. Сводка рассчитана по кабинету, периоду и артикулу.", scope)
    channels = Sheet("Виды операций", (Column("Вид операции", 42), COUNT, AMOUNT),
                     tuple((row["label"], row["count"], row["amount_kopecks"] if has_entries else None) for row in data["channels"]),
                     "Суммы по видам проведённых операций. Аннулированные записи исключены.", scope)
    products = Sheet("Товары", (ACCOUNT, ARTICLE, Column("Товар", 44), COUNT, AMOUNT,
                                Column("Возвратов", 16, "integer"), Column("Вернули покупателям, ₽", 27, "money"),
                                Column("Других операций", 22, "integer"), Column("Расходы на решение проблем, ₽", 35, "money"),
                                Column("Возвратов по отчёту WB", 30, "integer")),
                     tuple((names.get(row["account_id"], row["account_id"]), row["article"], row["name"],
                            row["count"], row["amount_kopecks"] if row["count"] else None, row["return_count"],
                            row["return_amount_kopecks"] if row["count"] else None, row["expense_count"],
                            row["expense_amount_kopecks"] if row["count"] else None, row["wb_history_count"])
                           for row in data["products"]),
                     "Возвраты через ЛК и вне ЛК показаны отдельно от расходов на решение проблем.", scope)
    caption = f"{scope} · {GROUPS[group]}"
    if operation_type:
        caption += " · " + OPERATION_LABELS.get(operation_type, operation_type)
    if group == "wb_history":
        detail = Sheet("Возвраты WB", (ACCOUNT, ARTICLE, Column("ID возврата WB", 30), Column("Дата WB", 20, "date"),
                                       Column("Чат CRM", 18), CLAIM, Column("Операции по заказу", 32), ISSUES),
                       tuple((names.get(row["account_id"], row["account_id"]), row["article"], row["sale_id"],
                              _day(row), row["chat_id"], row["request_number"], ", ".join(map(str, row["related_ids"])),
                              " · ".join(row["issues"])) for row in details),
                       "По дате возврата в отчёте WB. Эти записи не увеличивают суммы операций сотрудников.", caption)
    elif group == "wb_sales":
        detail = Sheet("Реализация WB", (ACCOUNT, ARTICLE, Column("ID строки WB", 24),
                                         Column("Дата операции", 20, "date"), Column("Сумма", 20, "decimal"),
                                         Column("Валюта", 12), Column("Чат CRM", 18), Column("ID отчёта WB", 24)),
                       tuple((names.get(row["account_id"], row["account_id"]), row["article"], row["rrd_id"],
                              _day(row), _decimal(row["amount"]), row["currency"], row["href"] or "", row.get("report_id")) for row in details),
                       "Операции возврата из отчёта о реализации WB. Суммы не являются подтверждёнными выплатами покупателям и не прибавляются к операциям сотрудников.", caption)
    elif group == "claims_without_payment":
        detail = Sheet("Заявки", (ACCOUNT, ARTICLE, CLAIM, Column("Дата заявки", 20, "date"), ISSUES),
                       tuple((names.get(row["account_id"], row["account_id"]), row["article"],
                              row["request_number"], _day(row), " · ".join(row.get("issues") or ()))
                             for row in details),
                       "Отбор по дате заявки. Отсутствие связи с операцией в CRM не доказывает отсутствие выплаты.",
                       caption)
    else:
        detail = Sheet("Операции", (Column("ID операции", 16), Column("ID отчёта", 15), ACCOUNT, ARTICLE,
                                   Column("Дата операции", 19, "date"), Column("Вид операции", 32), AMOUNT,
                                   CLAIM, ISSUES, Column("Связанные ID операций", 33)),
                       tuple((row["operation_id"], row["report_id"], names.get(row["account_id"], row["account_id"]),
                              row["article"], _day(row), row["type_label"], row["amount_kopecks"],
                              row["request_number"], " · ".join(row.get("issues") or ()),
                              ", ".join(map(str, row.get("related_ids") or ()))) for row in details),
                       "Отбор по дате операции. Возможные дубли требуют проверки и не вычитаются автоматически.",
                       caption)
    wb_sales = Sheet("Суммы реализации WB", (Column("Валюта", 15), Column("Сумма", 25, "decimal")),
                     tuple((row["currency"], _decimal(row["amount"])) for row in totals["wb_sales_amounts"]),
                     "Только сохранённые операции возврата из отчёта о реализации WB. Не суммировать с подтверждёнными выплатами покупателям. "
                     f"Строк без подтверждённой суммы или валюты: {totals['wb_sales_amount_unknown_count']}.", scope)
    return make_xlsx((summary, channels, products, detail, wb_sales))


@router.get("/api/analytics/finance.xlsx")
def finance_excel(request: Request, db: DbSession, account_id: str = "all", period: Period = "all",
                  anchor: date | None = None, date_from: date | None = None, date_to: date | None = None,
                  operation_type: str = Query("", max_length=40), article: str = Query("", max_length=80),
                  group: Group = "all"):
    _local_read(request)
    actor = getattr(request.state, "auth_user", None)
    if actor is None:
        raise HTTPException(401, "login_required")
    if not actor.can("exports"):
        raise HTTPException(403, "Нет права «Выгрузки в Excel»")
    _start_consistent_read(db)
    # Fix today's anchor once so a request crossing Moscow midnight retains the same caption.
    anchor = anchor or datetime.now(MOSCOW).date()
    article, operation_type = article.strip(), operation_type.strip()
    data = finance_analytics(db, account_id=account_id, period=period, anchor=anchor, date_from=date_from,
                             date_to=date_to, operation_type=operation_type, article=article, group=group,
                             page=1, page_size=20, export_all=True)
    accounts = analytics_account_ids(db, account_id)
    names = dict(db.execute(select(Account.id, Account.name).where(Account.id.in_(accounts))).all())
    span = "За всё время"
    if period != "all":
        window = period_parameters(account_id, period, anchor, date_from, date_to, "", article)
        span = f"{window.start:%d.%m.%Y} — {window.end:%d.%m.%Y}"
    scope = f"{analytics_scope_label(account_id, names, 'Все кабинеты')} · {span}"
    if article:
        scope += f" · Артикул WB {article}"
    payload = _workbook(data, names, scope, operation_type)
    return Response(payload, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="wb-crm-finance-{datetime.now(MOSCOW):%Y%m%d}.xlsx"',
                             "Cache-Control": "no-store, max-age=0"})
