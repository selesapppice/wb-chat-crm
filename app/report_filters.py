"""Shared selection for report history and the two dated Excel sheets."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import case, func, or_, select, union_all
from sqlalchemy.orm import Session

from .case_services import _return_detail
from .chat_filters import _json_text
from .config import get_settings
from .account_registry import enabled_account_filter
from .models import (
    Account, Chat, ManagerReport, ManagerReportOperation, NegativeReviewClassification,
    OrderSnapshot, ProductSnapshot, ReturnSnapshot, ReviewSnapshot,
)
from .review_f12 import f12_projection, review_raw


ReportOutcome = Literal[
    "unresolved", "deleted", "rating_raised", "supplemented", "complaint_approved",
    "excluded", "temporarily_hidden", "generated", "other",
]
REPORT_OUTCOME_LABELS = {
    "unresolved": "Не указан", "deleted": "Удалён покупателем", "rating_raised": "Повышена оценка",
    "supplemented": "Отзыв дополнен", "complaint_approved": "Жалоба одобрена",
    "excluded": "Исключён из рейтинга", "temporarily_hidden": "Временно скрыт",
    "generated": "Сгенерирован (новый отзыв)", "other": "Другой результат",
}
FINAL_REPORTED_NEGATIVE_RESULTS = {"deleted", "rating_raised", "supplemented", "complaint_approved", "excluded"}


class ReportFilters(BaseModel):
    account_id: str = "all"
    employee: str = Field(default="", max_length=120)
    status: Literal["all", "draft", "complete"] = "all"
    date_from: date | None = None
    date_to: date | None = None
    q: str = Field(default="", max_length=120)
    article: str = Field(default="", max_length=80)
    category: str = Field(default="", max_length=180)
    reason: str = Field(default="", max_length=120)
    result: Literal["all"] | ReportOutcome = "all"
    expenses: Literal["all", "yes", "no"] = "all"

    def during(self, query, date_column):
        if self.date_from:
            query = query.where(date_column >= self.date_from)
        if self.date_to:
            query = query.where(date_column <= self.date_to)
        return query


HistoryFilters = Annotated[ReportFilters, Depends()]


def _review_category(raw):
    projection = f12_projection(raw) or {}
    product = projection.get("productInfo")
    value = product.get("category") if isinstance(product, dict) else None
    return value if isinstance(value, str) else None


def _return_reason(raw):
    value = _return_detail(review_raw(raw), ("userReasonID",))
    return str(value).strip() if type(value) in (str, int, float) else None


def _fold(value):
    return value.casefold() if isinstance(value, str) else None


def _register_text_functions(db: Session):
    # SQLite's own lower()/NOCASE handles ASCII only. Reuse the canonical WB
    # parsers for historical payloads without persisting derived information.
    connection = db.connection()
    if not connection.info.get("report_history_functions"):
        driver = connection.connection.driver_connection
        driver.create_function("report_fold", 1, _fold, deterministic=True)
        driver.create_function("report_review_category", 1, _review_category, deterministic=True)
        driver.create_function("report_return_reason", 1, _return_reason, deterministic=True)
        connection.info["report_history_functions"] = True


def _report_operations():
    return select(ManagerReportOperation).where(
        ManagerReportOperation.account_id == ManagerReport.account_id,
        ManagerReportOperation.report_id == ManagerReport.id,
        ManagerReportOperation.voided_at.is_(None),
    ).correlate(ManagerReport)


def _linked_rids():
    return union_all(
        select(OrderSnapshot.rid).where(
            OrderSnapshot.account_id == ManagerReport.account_id,
            OrderSnapshot.chat_id == ManagerReport.chat_id,
            OrderSnapshot.rid != "",
        ).correlate(ManagerReport),
        _report_operations().with_only_columns(ManagerReportOperation.order_rid).where(
            ManagerReportOperation.order_rid != "",
        ),
    )


def _linked_review_ids():
    return union_all(
        select(ManagerReport.review_feedback_id).correlate(ManagerReport),
        _report_operations().with_only_columns(ManagerReportOperation.review_feedback_id),
        select(ReviewSnapshot.feedback_id).where(
            ReviewSnapshot.account_id == ManagerReport.account_id,
            ReviewSnapshot.rid.in_(_linked_rids()),
        ).correlate(ManagerReport),
    )


def _classifications():
    return select(NegativeReviewClassification.feedback_id).where(
        NegativeReviewClassification.account_id == ManagerReport.account_id,
        NegativeReviewClassification.feedback_id.in_(_linked_review_ids()),
    ).correlate(ManagerReport)


def report_article():
    return func.coalesce(func.nullif(ManagerReport.nm_id, ""), Chat.article)


def _category_match(category: str):
    card = select(ProductSnapshot.id).where(
        ProductSnapshot.account_id == ManagerReport.account_id, ProductSnapshot.nm_id == report_article(),
        func.report_fold(_json_text(ProductSnapshot.card_json, "$.subject")) == category.casefold(),
    ).correlate(ManagerReport, Chat)
    review = select(ReviewSnapshot.id).where(
        ReviewSnapshot.account_id == ManagerReport.account_id,
        ReviewSnapshot.feedback_id.in_(_linked_review_ids()),
        func.report_fold(func.report_review_category(ReviewSnapshot.raw_json)) == category.casefold(),
    ).correlate(ManagerReport)
    classified = _classifications().where(
        NegativeReviewClassification.category_key == " ".join(category.casefold().split()),
    )
    return or_(card.exists(), review.exists(), classified.exists())


def _reason_match(reason: str):
    raw_codes = NegativeReviewClassification.reason_codes_json
    valid_codes = case((func.json_valid(raw_codes) == 1, raw_codes), else_="[]")
    codes = func.json_each(valid_codes).table_valued("value")
    classified = _classifications().where(
        func.json_type(valid_codes) == "array",
        select(codes.c.value).where(codes.c.value == reason).correlate(NegativeReviewClassification).exists(),
    )
    requests = union_all(
        select(ManagerReport.return_request_number).correlate(ManagerReport),
        _report_operations().with_only_columns(ManagerReportOperation.return_request_number),
    )
    claim = select(ReturnSnapshot.id).where(
        ReturnSnapshot.account_id == ManagerReport.account_id,
        or_(ReturnSnapshot.request_number.in_(requests) & (ReturnSnapshot.request_number != ""),
            ReturnSnapshot.rid.in_(_linked_rids())),
        func.report_return_reason(ReturnSnapshot.raw_json) == reason,
    ).correlate(ManagerReport)
    return or_(classified.exists(), claim.exists())


def report_selection(db: Session, filters: ReportFilters):
    """Return one row per report; each caller applies its own date column."""
    if filters.date_from and filters.date_to and filters.date_from > filters.date_to:
        raise HTTPException(422, "invalid_date_range")
    accounts = dict(db.execute(select(Account.id, Account.name).where(
        enabled_account_filter(get_settings().active_account_ids),
    )).all())
    if filters.account_id != "all":
        if filters.account_id not in accounts:
            raise HTTPException(404, "Кабинет не найден")
        accounts = {filters.account_id: accounts[filters.account_id]}

    query = select(ManagerReport, Chat).join(Chat, Chat.id == ManagerReport.chat_id).where(
        ManagerReport.account_id.in_(accounts), Chat.account_id == ManagerReport.account_id,
    )
    if not get_settings().demo_mode:
        query = query.where(Chat.is_demo.is_(False))
    if filters.q or filters.employee or filters.category or filters.reason:
        _register_text_functions(db)
    if employee := filters.employee.strip():
        query = query.where(func.instr(func.report_fold(ManagerReport.employee_name), employee.casefold()) > 0)
    if filters.status != "all":
        query = query.where(ManagerReport.status == filters.status)
    if needle := filters.q.strip().casefold():
        query = query.where(or_(*(func.instr(func.report_fold(column), needle) > 0 for column in (
            report_article(), ManagerReport.product_name, ManagerReport.comment, Chat.buyer_name,
        ))))
    if article := filters.article.strip():
        query = query.where(report_article() == article)
    if category := filters.category.strip():
        query = query.where(_category_match(category))
    if reason := filters.reason.strip():
        query = query.where(_reason_match(reason))
    if filters.result != "all":
        query = query.where(ManagerReport.negative_result == filters.result)
    if filters.expenses != "all":
        paid = _report_operations().where(ManagerReportOperation.amount_kopecks > 0).exists()
        query = query.where(paid if filters.expenses == "yes" else ~paid)
    return accounts, query
