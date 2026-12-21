"""Excel export of account-scoped reports and actual operations.

Contact details and free-text notes are deliberately outside this provisional
field set: TZ 2.0 leaves their export permissions for later agreement.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from .analytics_calendar import MOSCOW
from .database import SessionLocal
from .models import ManagerReport, ManagerReportOperation
from .report_filters import HistoryFilters, REPORT_OUTCOME_LABELS, report_article, report_selection
from .report_attribution import ATTRIBUTION_NOTE, ReportAttribution
from .report_operations import OPERATION_LABELS
from .request_guard import require_own_page
from .user_auth import users_exist
from .xlsx_export import Column, Sheet, make_xlsx


router = APIRouter()


def get_export_db():
    with SessionLocal() as db:
        yield db


DbSession = Annotated[Session, Depends(get_export_db)]


REPORT_COLUMNS = (
    Column("ID отчёта", 15), Column("Кабинет", 29), Column("ID чата", 15),
    Column("Артикул WB", 20), Column("Товар", 40), Column("Имя в отчёте", 25),
    Column("Дата отчёта", 17, "date"), Column("Статус", 17),
    Column("Результат по отзыву", 24), Column("ID отзыва", 25),
    Column("Автор отчёта", 30), Column("Исполнитель по чату", 30),
    Column("Исход для сводки", 26), Column("ID отзыва для сводки", 25), Column("Исполнитель по отзыву", 30),
    Column("Статус для сводки", 25), Column("ID нового отзыва WB", 28), Column("Проверка нового отзыва", 52),
)
OPERATION_COLUMNS = (
    Column("ID операции", 16), Column("ID отчёта", 16), Column("Кабинет", 29),
    Column("ID чата", 15), Column("Артикул WB", 20), Column("Имя в отчёте", 25),
    Column("Дата операции", 18, "date"), Column("Вид операции", 26),
    Column("Сумма, ₽", 18, "money"), Column("Номер заявки", 26),
    Column("RID заказа", 25), Column("ID отзыва", 25),
    Column("Аннулирована", 17), Column("Источник", 21),
    Column("Автор записи операции", 30),
)
STATUS = {"draft": "Черновик", "complete": "Завершён"}


def _local_read(request: Request) -> None:
    require_own_page(request, check_client=False, local_scheme="http")


@router.get("/api/report-export.xlsx")
def report_excel(
    request: Request,
    db: DbSession,
    filters: HistoryFilters,
):
    _local_read(request)
    if users_exist(db):
        principal = getattr(request.state, "auth_user", None)
        if principal is None:
            raise HTTPException(401, "login_required")
        if not (principal.can("exports") and principal.can("reports.all")):
            raise HTTPException(403, "Нужны права «Выгрузки в Excel» и «Отчёты всех сотрудников»")
    account_names, selection = report_selection(db, filters)
    reports_query = filters.during(
        selection.with_only_columns(ManagerReport, report_article()).where(
            ManagerReport.excluded_from_statistics.is_(False),
        ), ManagerReport.report_date,
    )
    reports = db.execute(reports_query.order_by(
        ManagerReport.report_date.desc(), ManagerReport.updated_at.desc(), ManagerReport.id.desc(),
    ).limit(100_001)).all()

    operations_query = selection.join_from(ManagerReport, ManagerReportOperation, (
        (ManagerReportOperation.report_id == ManagerReport.id) &
        (ManagerReportOperation.account_id == ManagerReport.account_id)
    )).with_only_columns(ManagerReport, ManagerReportOperation, report_article()).where(
        ManagerReport.excluded_from_statistics.is_(False),
    )
    operations_query = filters.during(operations_query, ManagerReportOperation.operation_date)
    operations = db.execute(operations_query.order_by(
        ManagerReportOperation.operation_date, ManagerReportOperation.id,
    ).limit(100_001)).all()

    # Refuse a partial file: a truncated export could be mistaken for a full one.
    if len(reports) > 100_000 or len(operations) > 100_000:
        raise HTTPException(413, "Экспорт превышает 100 000 строк на лист; выберите период")
    credit = ReportAttribution(db, account_names, filters.date_to)
    chosen = credit.unique_outcomes(db, (report for report, _ in reports))
    credited = {report_id: uid for _, uid, _, report_id in chosen.values()}
    report_rows = []
    for report, article in reports:
        feedback, result, _, _ = credit.outcome(report)
        status = credit.status(report)
        has_result = status == "complete" and feedback and result and result != "unresolved"
        check = credit.replacement_checks.get(report.id, {}) if result == "generated" else {}
        report_rows.append((
            str(report.id), account_names[report.account_id], str(report.chat_id),
            article, report.product_name, report.employee_name, report.report_date,
            STATUS.get(report.status, report.status), REPORT_OUTCOME_LABELS.get(report.negative_result, report.negative_result),
            report.review_feedback_id, credit.name(report.author_user_id),
            credit.name(credit.report_worker(report)) if status == "complete" else None,
            REPORT_OUTCOME_LABELS.get(result, result) if has_result else None, feedback if has_result else None,
            credit.name(credited[report.id]) if report.id in credited else None,
            STATUS.get(status, status), check.get("replacement_feedback_id"), check.get("replacement_note"),
        ))
    operation_rows = tuple((
        str(operation.id), str(report.id), account_names[report.account_id],
        str(report.chat_id), article, report.employee_name,
        operation.operation_date if operation.operation_date else "Дата неизвестна",
        OPERATION_LABELS.get(operation.operation_type, operation.operation_type),
        operation.amount_kopecks, operation.return_request_number,
        operation.order_rid, operation.review_feedback_id,
        "Да" if operation.voided_at else "Нет",
        "Старый отчёт" if operation.source == "legacy_report" else "Внесено в CRM",
        credit.name(credit.operation_authors.get(operation.id)),
    ) for report, operation, article in operations)
    period = (f"Период: {filters.date_from.isoformat() if filters.date_from else 'без начала'} — "
              f"{filters.date_to.isoformat() if filters.date_to else 'без конца'}")
    scope = f"Кабинет: {account_names.get(filters.account_id, 'Все кабинеты')}; {period}"
    workbook = make_xlsx((
        Sheet("Отчёты", REPORT_COLUMNS, report_rows,
              "Отбор по дате отчёта. «Статус» отражает текущую запись. «Статус для сводки» и исход относятся к концу периода. "
              "Исполнитель по отзыву указан один раз для каждого сохранённого отзыва кабинета среди выбранных строк. "
              + ATTRIBUTION_NOTE, scope),
        Sheet("Операции", OPERATION_COLUMNS, operation_rows,
              "Период по фактической дате. Аннулированные показаны для истории, но не входят в суммы CRM.",
              scope + "; старые операции без даты включаются только без периода"),
    ))
    filename = f"wb-crm-reports-{datetime.now(MOSCOW):%Y%m%d}.xlsx"
    return Response(
        workbook,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"',
                 "Cache-Control": "no-store, max-age=0"},
    )
