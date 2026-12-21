"""Локальные отчёты менеджеров, привязанные к чату и кабинету WB."""

from __future__ import annotations

import json
from collections import Counter
from datetime import date, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .config import get_settings
from .response_cache import cached_endpoint
from .analytics_calendar import MOSCOW, business_day, in_period
from .review_answer_evidence import review_answer_state
from .account_registry import analytics_account_ids, enabled_account_filter, enabled_account_ids, is_enabled_account
from .database import SessionLocal
from .models import (
    Account, Chat, ChatSendReceipt, Message, ManagerReport, ManagerReportOperation, ManagerReportRevision,
    ReturnSnapshot, ReviewSnapshot, utcnow,
)
from .request_guard import require_own_page
from .user_auth import Principal, users_exist
from .report_statistics import review_event_units
from .replacement_reviews import replacement_checks, negative_page_data, is_final
from .negative_feedback import reason_breakdown
from .report_follow_up import follow_up_payload
from .report_visibility import visible_reports, can_view_report, require_report_view
from .report_attribution import ATTRIBUTION_NOTE, ReportAttribution
from .staff_work import _utc
from .report_filters import FINAL_REPORTED_NEGATIVE_RESULTS, HistoryFilters, REPORT_OUTCOME_LABELS, ReportOutcome, report_article, report_selection
from .report_operations import (
    OPERATION_LABELS, RETURN_TYPES, operation_snapshot, record_revision, report_snapshot, sync_legacy_operation,
)


router = APIRouter()
REPORT_WRITE_PILOTS = ("zhelezoglo", "darashina")
ReportAccountId = Annotated[str, Field(min_length=1, max_length=100)]

# Only a manually recorded outcome can be attributed to an employee. A WB
# temporarily-hidden status is intermediate and must not become a completed
# negative-review result merely because it was observed in the source.
REPORTED_NEGATIVE_RESULTS = REPORT_OUTCOME_LABELS.keys() - {"unresolved"}


def get_report_db():
    with SessionLocal() as db:
        yield db


DbSession = Annotated[Session, Depends(get_report_db)]


def _local_write(request: Request) -> None:
    require_own_page(request, check_client=False, local_scheme="http")


def _chat(db: Session, chat_id: int, account_id: str, *, writing=False) -> Chat:
    scope = REPORT_WRITE_PILOTS if writing else get_settings().active_account_ids
    chat = db.scalar(select(Chat).join(Account, Account.id == Chat.account_id).where(
        Chat.id == chat_id, Chat.account_id == account_id, enabled_account_filter(scope)))
    if chat is None or (chat.is_demo and not get_settings().demo_mode):
        raise HTTPException(404, "Чат не найден в выбранном кабинете")
    return chat


def _actor(request: Request, db: Session) -> Principal | None:
    """Use the verified session identity; allow the pre-setup laptop prototype."""
    principal = getattr(request.state, "auth_user", None)
    if principal is None and users_exist(db):
        raise HTTPException(401, "login_required")
    return principal


def _reply_access(db: Session, principal: Principal | None, reports) -> set[tuple[str, int]]:
    """Only the latest confirmed local reply can grant additional editing access."""
    if principal is None or principal.can("reports.all"):
        return set()
    ids = sorted({r.chat_id for r in reports if r.author_user_id != principal.id})
    granted = set()
    receipt = ChatSendReceipt
    for start in range(0, len(ids), 400):
        replies = select(
            Chat.account_id.label("account_id"), Chat.id.label("chat_id"), Message.actor_user_id.label("actor"),
            func.row_number().over(partition_by=Chat.id, order_by=(
                Message.occurred_at.desc(), Message.id.desc())).label("position"),
        ).join_from(Chat, Message, (Chat.id == Message.chat_id) & (Chat.account_id == Message.account_id)
        ).join(receipt, (receipt.account_id == Chat.account_id) & (receipt.wb_chat_id == Chat.wb_chat_id)
               & (receipt.message_id == Message.id) & (receipt.actor_user_id == Message.actor_user_id)
        ).where(Chat.id.in_(ids[start:start + 400]), Chat.is_demo.is_(False),
                Message.sender == "seller", Message.delivery_status == "sent",
                receipt.status == "sent").subquery()
        granted.update(db.execute(select(replies.c.account_id, replies.c.chat_id).where(
            replies.c.position == 1, replies.c.actor == principal.id)))
    return granted


def _can_edit(db, report: ManagerReport, principal: Principal | None, replies=None) -> bool:
    if principal is not None and principal.can("read_only"):
        return False
    return (principal is None or principal.can("reports.all") or report.author_user_id == principal.id
            or (report.account_id, report.chat_id) in (replies if replies is not None else _reply_access(db, principal, [report])))


def chat_report_summary(db: Session, chat: Chat, principal: Principal | None) -> dict:
    """Only the state and allowed actions needed beside the selected dialogue."""
    restricted = {
        "id": None, "status": "restricted", "can_view": False, "can_create": False, "can_edit": False,
        "follow_up": {"pending": False, "message_id": None, "received_at": None},
    }
    if principal is not None and not principal.can("reports"):
        return restricted
    writable = is_enabled_account(db, chat.account_id, REPORT_WRITE_PILOTS)
    report = db.scalar(select(ManagerReport).join(Account, Account.id == ManagerReport.account_id).where(
        enabled_account_filter(get_settings().active_account_ids),
        ManagerReport.account_id == chat.account_id, ManagerReport.chat_id == chat.id,
    ).order_by(ManagerReport.created_at.asc(), ManagerReport.id.asc()).limit(1))
    if report and not can_view_report(db, report, principal):
        return restricted
    return {
        "can_view": True,
        "id": report.id if report else None,
        "status": ("excluded_from_statistics" if report.excluded_from_statistics else report.status) if report else "missing",
        **({"excluded_from_statistics": True} if report and report.excluded_from_statistics else {}),
        "can_create": report is None and writable and not (principal and principal.can("read_only")),
        "can_edit": bool(report and writable and _can_edit(db, report, principal)),
        "follow_up": follow_up_payload(report) if report else {"pending": False, "message_id": None, "received_at": None},
    }


def _require_report_editor(request: Request, db: Session, report: ManagerReport) -> Principal | None:
    principal = _actor(request, db)
    if not is_enabled_account(db, report.account_id, REPORT_WRITE_PILOTS):
        raise HTTPException(404, "Отчёт не найден в выбранном кабинете")
    if not _can_edit(db, report, principal):
        raise HTTPException(403, "report_author_or_manager_required")
    return principal


def _payload(db, report: ManagerReport, chat: Chat | None = None, *, detail: bool = True, replies=None,
             principal: Principal | None = None, writable: bool = True, checks=None, view_checked=False) -> dict:
    if not view_checked:
        require_report_view(db, report, principal)
    if checks is None and report.negative_result == "generated":
        checks = replacement_checks(db, [report.account_id])
    related = {}
    if detail and report.chat_id:
        from .report_context import report_context
        linked = chat or db.get(Chat, report.chat_id)
        if linked and linked.account_id == report.account_id:
            related = report_context(db, linked)
    return {
        **({"related": related} if detail else {}),
        "id": report.id,
        "account_id": report.account_id,
        "chat_id": report.chat_id,
        "author_user_id": report.author_user_id,
        "can_edit": writable and _can_edit(db, report, principal, replies),
        "employee_name": report.employee_name,
        "report_date": report.report_date.isoformat(),
        "nm_id": report.nm_id or (chat.article if chat and not detail else None),
        "product_name": report.product_name,
        "buyer_name": chat.buyer_name if chat else None,
        "return_channel": report.return_channel,
        "return_request_number": report.return_request_number,
        "amount_kopecks": report.amount_kopecks,
        "negative_result": report.negative_result,
        "replacement_feedback_id": report.replacement_feedback_id,
        "excluded_from_statistics": report.excluded_from_statistics,
        **(checks or {}).get(report.id, {}),
        "review_feedback_id": report.review_feedback_id,
        "status": report.status,
        "follow_up": follow_up_payload(report),
        "created_at": report.created_at.isoformat(),
        "updated_at": report.updated_at.isoformat(),
        **({"return_phone": report.return_phone, "comment": report.comment} if detail else {}),
    }


def _operation_payload(row: ManagerReportOperation, *, detail: bool = True) -> dict:
    return {
        "id": row.id, "report_id": row.report_id, "account_id": row.account_id,
        "client_key": row.client_key,
        "operation_date": row.operation_date.isoformat() if row.operation_date else None,
        "date_source": "unknown_legacy" if row.source == "legacy_report" and row.operation_date is None else "entered",
        "operation_type": row.operation_type, "amount_kopecks": row.amount_kopecks,
        "return_request_number": row.return_request_number,
        "order_rid": row.order_rid, "review_feedback_id": row.review_feedback_id,
        "purpose": row.purpose, "source": row.source,
        "voided_at": row.voided_at.isoformat() if row.voided_at else None,
        "created_at": row.created_at.isoformat(), "updated_at": row.updated_at.isoformat(),
        **({"return_phone": row.return_phone} if detail else {}),
    }


def _report(db: Session, report_id: int, account_id: str) -> ManagerReport:
    settings = get_settings()
    query = select(ManagerReport).join(Account, Account.id == ManagerReport.account_id).join(
        Chat, (Chat.id == ManagerReport.chat_id) & (Chat.account_id == ManagerReport.account_id),
    ).where(ManagerReport.id == report_id, ManagerReport.account_id == account_id,
            enabled_account_filter(settings.active_account_ids))
    if not settings.demo_mode:
        query = query.where(Chat.is_demo.is_(False))
    report = db.scalar(query)
    if report is None:
        raise HTTPException(404, "Отчёт не найден в выбранном кабинете")
    return report


def _report_operations(db: Session, report: ManagerReport) -> list[ManagerReportOperation]:
    return db.scalars(select(ManagerReportOperation).where(
        ManagerReportOperation.report_id == report.id,
        ManagerReportOperation.account_id == report.account_id,
    ).order_by(ManagerReportOperation.operation_date.desc().nullslast(),
               ManagerReportOperation.created_at.desc(), ManagerReportOperation.id.desc())).all()


class CreateReport(BaseModel):
    account_id: ReportAccountId


class EditReport(BaseModel):
    account_id: ReportAccountId
    expected: dict[str, str | None] | None = Field(default=None, max_length=12)
    nm_id: str | None = Field(default=None, max_length=80)
    product_name: str | None = Field(default=None, max_length=300)
    employee_name: str | None = Field(default=None, max_length=120)
    report_date: date | None = None
    return_channel: Literal["none", "in_lk", "outside_lk"] | None = None
    return_request_number: str | None = Field(default=None, max_length=180)
    return_phone: str | None = Field(default=None, max_length=40)
    amount_kopecks: int | None = Field(default=None, ge=0, le=1_000_000_000_000)
    comment: str | None = Field(default=None, max_length=10_000)
    negative_result: ReportOutcome | None = None
    replacement_feedback_id: str | None = Field(default=None, max_length=180)
    review_feedback_id: str | None = Field(default=None, max_length=180)
    status: Literal["draft", "complete"] | None = None


OperationType = Literal["in_lk", "outside_lk", "partial_compensation", "write_off",
                        "reverse_logistics", "replacement", "other_expense"]


class CreateOperation(BaseModel):
    account_id: ReportAccountId
    client_key: str = Field(min_length=8, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")
    operation_date: date
    operation_type: OperationType
    amount_kopecks: int = Field(gt=0, le=1_000_000_000_000)
    return_request_number: str | None = Field(default=None, max_length=180)
    order_rid: str | None = Field(default=None, max_length=180)
    review_feedback_id: str | None = Field(default=None, max_length=180)
    return_phone: str | None = Field(default=None, max_length=40)
    purpose: str | None = Field(default=None, max_length=2000)


class EditOperation(BaseModel):
    account_id: ReportAccountId
    operation_date: date | None = None
    operation_type: OperationType | None = None
    amount_kopecks: int | None = Field(default=None, gt=0, le=1_000_000_000_000)
    return_request_number: str | None = Field(default=None, max_length=180)
    order_rid: str | None = Field(default=None, max_length=180)
    review_feedback_id: str | None = Field(default=None, max_length=180)
    return_phone: str | None = Field(default=None, max_length=40)
    purpose: str | None = Field(default=None, max_length=2000)


class VoidOperation(BaseModel):
    account_id: ReportAccountId


def _clean_operation_fields(values: dict) -> dict:
    cleaned = dict(values)
    for key in ("return_request_number", "order_rid", "review_feedback_id", "return_phone", "purpose"):
        if key in cleaned:
            cleaned[key] = (cleaned[key] or "").strip() or None
    return cleaned


def _validate_operation(values: dict, *, allow_unknown_legacy_date: bool = False) -> None:
    if values["operation_type"] not in OPERATION_LABELS:
        raise HTTPException(422, "Укажите вид операции")
    if values.get("operation_date") is None and not allow_unknown_legacy_date:
        raise HTTPException(422, "Укажите дату фактической операции")
    if values.get("amount_kopecks") is None or values["amount_kopecks"] <= 0:
        raise HTTPException(422, "Укажите фактическую сумму операции")
    if values.get("operation_type") == "in_lk" and not values.get("return_request_number"):
        raise HTTPException(422, "Для возврата в ЛК нужен ID заявки")
    if values.get("operation_type") == "outside_lk" and not values.get("return_phone"):
        raise HTTPException(422, "Для возврата вне ЛК нужен номер телефона")
    if values["operation_type"] not in RETURN_TYPES and not values.get("purpose"):
        raise HTTPException(422, "Укажите назначение расхода")


def _operation(db: Session, report_id: int, operation_id: int, account_id: str) -> tuple[ManagerReport, ManagerReportOperation]:
    report = _report(db, report_id, account_id)
    row = db.get(ManagerReportOperation, operation_id)
    if row is None or row.report_id != report.id or row.account_id != report.account_id:
        raise HTTPException(404, "Операция не найдена в выбранном отчёте")
    return report, row


@router.get("/api/chats/{chat_id}/reports")
def chat_reports(chat_id: int, account_id: str, request: Request, db: DbSession):
    _chat(db, chat_id, account_id)
    principal = _actor(request, db)
    rows = db.scalars(select(ManagerReport).where(
        ManagerReport.chat_id == chat_id, ManagerReport.account_id == account_id, visible_reports(principal),
    ).order_by(ManagerReport.updated_at.desc())).all()
    writable = is_enabled_account(db, account_id, REPORT_WRITE_PILOTS)
    replies = _reply_access(db, principal, rows)
    return {"reports": [_payload(db, row, detail=False, principal=principal, writable=writable, replies=replies, view_checked=True) for row in rows]}


@router.post("/api/chats/{chat_id}/reports", status_code=201)
def create_chat_report(chat_id: int, body: CreateReport, request: Request, db: DbSession):
    _local_write(request)
    chat = _chat(db, chat_id, body.account_id, writing=True)
    principal = _actor(request, db)
    existing = db.scalar(select(ManagerReport).where(
        ManagerReport.account_id == chat.account_id,
        ManagerReport.chat_id == chat.id,
    ).order_by(ManagerReport.created_at.asc(), ManagerReport.id.asc()))
    if existing is not None:
        return _payload(db, existing, chat, principal=principal)
    from .report_context import report_context
    related = report_context(db, chat)
    product = related["product"]
    report = ManagerReport(
        account_id=chat.account_id, chat_id=chat.id, nm_id=product.get("nm_id") or chat.article,
        review_feedback_id=related["review"].get("feedback_id"),
        product_name=(product.get("title") or chat.product or "")[:300], report_date=utcnow().astimezone(MOSCOW).date(),
        author_user_id=principal.id if principal else None,
        employee_name=principal.display_name if principal else "",
    )
    db.add(report)
    try:
        db.flush()
        record_revision(db, report, "report_created", None, report_snapshot(report), event_key="report-created",
                        actor_user_id=principal.id if principal else None,
                        actor_name=principal.display_name if principal else None)
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(ManagerReport).where(
            ManagerReport.account_id == chat.account_id,
            ManagerReport.chat_id == chat.id,
        ).order_by(ManagerReport.created_at.asc(), ManagerReport.id.asc()))
        if existing is None:
            raise
        return _payload(db, existing, chat, principal=principal)
    db.refresh(report)
    return _payload(db, report, chat, principal=principal)


@router.get("/api/reports/{report_id}")
def report_detail(report_id: int, account_id: str, request: Request, db: DbSession):
    report = _report(db, report_id, account_id)
    principal = _actor(request, db)
    result = _payload(db, report, db.get(Chat, report.chat_id), principal=principal,
                      writable=is_enabled_account(db, account_id, REPORT_WRITE_PILOTS))
    result["operations"] = [_operation_payload(row) for row in _report_operations(db, report)]
    return result


@router.patch("/api/reports/{report_id}")
def edit_report(report_id: int, body: EditReport, request: Request, db: DbSession):
    _local_write(request)
    report = _report(db, report_id, body.account_id)
    principal = _require_report_editor(request, db, report)
    fields = body.model_dump(exclude_unset=True, exclude={"account_id", "expected"})
    if body.expected is not None:
        if set(body.expected) != set(fields):
            raise HTTPException(422, "Для каждого изменённого поля нужна исходная версия")
        # Serialize just this write, then recheck access and compare the fields being edited.
        # The database transaction ends with this request, never while someone types.
        db.execute(update(ManagerReport).where(
            ManagerReport.id == report_id, ManagerReport.account_id == body.account_id
        ).values(updated_at=ManagerReport.updated_at).execution_options(synchronize_session=False))
        db.refresh(report)
        _require_report_editor(request, db, report)
        def normal(value):
            return "" if value is None else str(value).strip()
        conflicts = [key for key, value in fields.items()
                     if normal(getattr(report, key)) not in (normal(body.expected[key]), normal(value))]
        if conflicts:
            db.rollback()
            raise HTTPException(409, {"code": "report_edit_conflict", "fields": conflicts})
    before = report_snapshot(report)
    old_phone = report.return_phone
    if "review_feedback_id" in fields and fields["review_feedback_id"]:
        feedback = db.scalar(select(ReviewSnapshot.id).where(
            ReviewSnapshot.account_id == body.account_id,
            ReviewSnapshot.feedback_id == fields["review_feedback_id"],
        ))
        if feedback is None:
            raise HTTPException(422, "Такого отзыва нет в выбранном кабинете")
    for key, value in fields.items():
        if key in {"employee_name", "comment"}:
            value = (value or "").strip()
        elif key in {"return_request_number", "return_phone", "review_feedback_id", "replacement_feedback_id", "nm_id", "product_name"}:
            value = (value or "").strip() or None
        elif value is None and key in {"report_date", "return_channel", "negative_result", "status"}:
            raise HTTPException(422, f"Поле {key} нельзя очистить")
        setattr(report, key, value)
    if report.negative_result != "generated":
        report.replacement_feedback_id = None
    if report.status == "complete":
        if not report.employee_name:
            raise HTTPException(422, "Укажите сотрудника")
        if report.return_channel == "in_lk" and (not report.return_request_number or report.amount_kopecks is None):
            raise HTTPException(422, "Для возврата в ЛК нужны номер заявки и сумма")
        if report.return_channel == "outside_lk" and (not report.return_phone or report.amount_kopecks is None):
            raise HTTPException(422, "Для возврата вне ЛК нужны телефон и сумма")
    changed = record_revision(db, report, "report_edited", before, report_snapshot(report),
                              phone_changed=old_phone != report.return_phone,
                              actor_user_id=principal.id if principal else None,
                              actor_name=principal.display_name if principal else None)
    if changed:
        report.updated_at = utcnow()
        if before["status"] != "complete" and report.status == "complete":
            report.follow_up_handled_at = report.updated_at
    legacy_finance_changed = any(
        getattr(report, key) != before[key]
        for key in ("return_channel", "return_request_number", "amount_kopecks")
    ) or old_phone != report.return_phone
    first_completion_without_operations = (
        before["status"] != "complete" and report.status == "complete"
        and not _report_operations(db, report)
    )
    if legacy_finance_changed or first_completion_without_operations:
        sync_legacy_operation(db, report, event="legacy_operation_updated",
                              actor_user_id=principal.id if principal else None,
                              actor_name=principal.display_name if principal else None)
    db.commit()
    db.refresh(report)
    result = _payload(db, report, db.get(Chat, report.chat_id), principal=principal)
    result["operations"] = [_operation_payload(row) for row in _report_operations(db, report)]
    return result


class CompleteFollowUp(BaseModel):
    account_id: ReportAccountId
    expected_message_id: int = Field(gt=0)


class StatisticsExclusionBody(BaseModel):
    account_id: ReportAccountId
    excluded: bool


@router.put("/api/reports/{report_id}/statistics-exclusion")
def set_report_statistics_exclusion(report_id: int, body: StatisticsExclusionBody,
                                    request: Request, db: DbSession):
    _local_write(request)
    report = _report(db, report_id, body.account_id)
    principal = _require_report_editor(request, db, report)
    if report.excluded_from_statistics != body.excluded:
        before = report_snapshot(report)
        report.excluded_from_statistics = body.excluded
        report.updated_at = utcnow()
        record_revision(db, report, "report_statistics_exclusion_changed", before, report_snapshot(report),
                        actor_user_id=principal.id if principal else None,
                        actor_name=principal.display_name if principal else None)
        db.commit()
        db.refresh(report)
    result = _payload(db, report, db.get(Chat, report.chat_id), principal=principal)
    result["operations"] = [_operation_payload(row) for row in _report_operations(db, report)]
    return result


@router.post("/api/reports/{report_id}/follow-up/complete")
def complete_report_follow_up(report_id: int, body: CompleteFollowUp, request: Request, db: DbSession):
    _local_write(request)
    report = _report(db, report_id, body.account_id)
    principal = _require_report_editor(request, db, report)
    _chat(db, report.chat_id, report.account_id)
    # One conditional database write guards both an outdated browser and a
    # concurrent ingest. No receipt is written if another user won this exact action.
    updated = db.execute(update(ManagerReport).where(
        ManagerReport.id == report.id, ManagerReport.account_id == body.account_id,
        ManagerReport.follow_up_message_id == body.expected_message_id, ManagerReport.follow_up_pending.is_(True),
    ).values(follow_up_pending=False, follow_up_handled_at=utcnow()).execution_options(synchronize_session=False))
    db.refresh(report)
    if report.follow_up_message_id != body.expected_message_id:
        db.rollback()
        raise HTTPException(409, "Сообщение для повторной обработки изменилось. Обновите отчёт и проверьте переписку.")
    if updated.rowcount:
        record_revision(db, report, "report_follow_up_completed", {"pending": True}, {"pending": False},
                        event_key=f"follow-up-completed:{body.expected_message_id}",
                        actor_user_id=principal.id if principal else None,
                        actor_name=principal.display_name if principal else None)
    db.commit()
    result = _payload(db, report, db.get(Chat, report.chat_id), principal=principal)
    result["operations"] = [_operation_payload(row) for row in _report_operations(db, report)]
    return result


@router.get("/api/reports/{report_id}/operations")
def report_operations(report_id: int, account_id: str, request: Request, db: DbSession):
    report = _report(db, report_id, account_id)
    require_report_view(db, report, _actor(request, db))
    return {"operations": [_operation_payload(row) for row in _report_operations(db, report)]}


@router.post("/api/reports/{report_id}/operations", status_code=201)
def add_report_operation(report_id: int, body: CreateOperation, request: Request, db: DbSession):
    _local_write(request)
    report = _report(db, report_id, body.account_id)
    principal = _require_report_editor(request, db, report)
    if body.client_key.startswith("legacy-report:"):
        raise HTTPException(422, "Зарезервированный ключ операции")
    fields = _clean_operation_fields(body.model_dump(exclude={"account_id", "client_key"}))
    _validate_operation(fields)
    if fields["review_feedback_id"] and db.scalar(select(ReviewSnapshot.id).where(
        ReviewSnapshot.account_id == report.account_id,
        ReviewSnapshot.feedback_id == fields["review_feedback_id"],
    )) is None:
        raise HTTPException(422, "Такого отзыва нет в выбранном кабинете")
    existing = db.scalar(select(ManagerReportOperation).where(
        ManagerReportOperation.report_id == report.id,
        ManagerReportOperation.client_key == body.client_key,
    ))
    if existing is not None:
        if existing.voided_at is None and all(getattr(existing, key) == value for key, value in fields.items()):
            return _operation_payload(existing)
        raise HTTPException(409, "Ключ операции уже использован для другой записи")
    row = ManagerReportOperation(
        report_id=report.id, account_id=report.account_id, client_key=body.client_key,
        source="manual", **fields,
    )
    db.add(row)
    try:
        db.flush()
        record_revision(db, report, "operation_created", None, operation_snapshot(row),
                        operation=row, phone_changed=bool(row.return_phone),
                        actor_user_id=principal.id if principal else None,
                        actor_name=principal.display_name if principal else None)
        report.updated_at = utcnow()
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(ManagerReportOperation).where(
            ManagerReportOperation.report_id == report.id,
            ManagerReportOperation.client_key == body.client_key,
        ))
        if existing is not None and existing.voided_at is None and all(
                getattr(existing, key) == value for key, value in fields.items()):
            return _operation_payload(existing)
        raise HTTPException(409, "Ключ операции уже использован для другой записи") from None
    db.refresh(row)
    return _operation_payload(row)


@router.patch("/api/reports/{report_id}/operations/{operation_id}")
def edit_report_operation(report_id: int, operation_id: int, body: EditOperation,
                          request: Request, db: DbSession):
    _local_write(request)
    report, row = _operation(db, report_id, operation_id, body.account_id)
    principal = _require_report_editor(request, db, report)
    if row.voided_at is not None:
        raise HTTPException(409, "Аннулированную операцию нельзя редактировать")
    fields = _clean_operation_fields(body.model_dump(exclude_unset=True, exclude={"account_id"}))
    proposed = {key: getattr(row, key) for key in (
        "operation_date", "operation_type", "amount_kopecks", "return_request_number",
        "order_rid", "review_feedback_id", "return_phone", "purpose",
    )}
    proposed.update(fields)
    _validate_operation(proposed, allow_unknown_legacy_date=(
        row.source == "legacy_report" and row.operation_date is None
        and "operation_date" not in fields
    ))
    if proposed["review_feedback_id"] and db.scalar(select(ReviewSnapshot.id).where(
        ReviewSnapshot.account_id == report.account_id,
        ReviewSnapshot.feedback_id == proposed["review_feedback_id"],
    )) is None:
        raise HTTPException(422, "Такого отзыва нет в выбранном кабинете")
    before = operation_snapshot(row)
    old_phone = row.return_phone
    for key, value in fields.items():
        setattr(row, key, value)
    if record_revision(db, report, "operation_edited", before, operation_snapshot(row),
                       operation=row, phone_changed=old_phone != row.return_phone,
                       actor_user_id=principal.id if principal else None,
                       actor_name=principal.display_name if principal else None):
        row.updated_at = report.updated_at = utcnow()
        db.commit()
        db.refresh(row)
    return _operation_payload(row)


@router.post("/api/reports/{report_id}/operations/{operation_id}/void")
def void_report_operation(report_id: int, operation_id: int, body: VoidOperation,
                          request: Request, db: DbSession):
    _local_write(request)
    report, row = _operation(db, report_id, operation_id, body.account_id)
    principal = _require_report_editor(request, db, report)
    if row.voided_at is None:
        before = operation_snapshot(row)
        row.voided_at = utcnow()
        record_revision(db, report, "operation_voided", before, operation_snapshot(row), operation=row,
                        actor_user_id=principal.id if principal else None,
                        actor_name=principal.display_name if principal else None)
        row.updated_at = report.updated_at = utcnow()
        db.commit()
        db.refresh(row)
    return _operation_payload(row)


@router.get("/api/reports/{report_id}/history")
def report_history(report_id: int, account_id: str, request: Request, db: DbSession,
                   cursor: Annotated[int | None, Query(ge=1, le=9223372036854775807)] = None,
                   limit: Annotated[int, Query(ge=1, le=300)] = 300):
    report = _report(db, report_id, account_id)
    require_report_view(db, report, _actor(request, db))
    revision = ManagerReportRevision
    query = select(revision).where(revision.report_id == report.id, revision.account_id == report.account_id)
    if cursor is not None:
        # Resolve only inside the authorised report. IDs alone do not order imported history.
        anchor = db.scalar(query.where(revision.id == cursor))
        if anchor is None:
            raise HTTPException(422, "Страница истории не найдена в этом отчёте")
        query = query.where((revision.created_at < anchor.created_at) |
                            ((revision.created_at == anchor.created_at) & (revision.id < anchor.id)))
    rows = db.scalars(query.order_by(revision.created_at.desc(), revision.id.desc()).limit(limit + 1)).all()
    history = []
    for row in rows[:limit]:
        changes = json.loads(row.changes_json or "{}")
        for key, change in changes.items():
            if key == "return_phone" or (isinstance(change, dict) and change.get("value_hidden")):
                changes[key] = {"changed": True, "value_hidden": True}
        history.append({
            "id": row.id, "event": row.event, "operation_id": row.operation_id,
            "changes": changes, "actor_name": row.actor_name, "actor_user_id": row.actor_user_id,
            "created_at": row.created_at.isoformat(),
        })
    return {"history": history, "has_more": len(rows) > limit,
            "next_cursor": rows[limit - 1].id if len(rows) > limit else None}


@router.get("/api/reports")
def list_reports(
    request: Request,
    db: DbSession,
    filters: HistoryFilters,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=300, ge=1, le=1000),
):
    principal = _actor(request, db)
    _, selection = report_selection(db, filters)
    query = filters.during(selection, ManagerReport.report_date).where(visible_reports(principal))
    total = db.scalar(query.with_only_columns(func.count(ManagerReport.id))) or 0
    offset = (page - 1) * page_size
    rows = db.execute(query.order_by(
        ManagerReport.report_date.desc(), ManagerReport.updated_at.desc(), ManagerReport.id.desc(),
    ).offset(offset).limit(page_size)).all() if offset < total else []
    writable = set(enabled_account_ids(db, REPORT_WRITE_PILOTS))
    replies = _reply_access(db, principal, [report for report, _ in rows])
    checks = replacement_checks(db, {r.account_id for r, _ in rows if r.negative_result == "generated"})
    return {
        "reports": [_payload(db, report, chat, detail=False, principal=principal, writable=report.account_id in writable, replies=replies, checks=checks, view_checked=True)
                    for report, chat in rows],
        "total": total, "has_more": offset + len(rows) < total,
        "page": page, "page_size": page_size,
    }


@router.get("/api/report-summary")
@cached_endpoint("report_summary")
def report_summary(db: DbSession, account_id: str = "all", date_from: date | None = None, date_to: date | None = None,
                   negative_group: Literal["all", "handled", "covered", "remaining"] | None = None,
                   negative_page: Annotated[int, Query(ge=1)] = 1):
    return _report_summary(db, account_id, date_from, date_to, negative_group, negative_page)


def _report_summary(db, account_id="all", date_from=None, date_to=None,
                    negative_group=None, negative_page=1, *, export_size=None):
    ids = analytics_account_ids(db, account_id)
    if not ids:
        if negative_group and export_size is None:
            return negative_page_data([], [], {}, set(), {}, negative_group, negative_page)
        return {**({"negative_records": negative_page_data([], [], {}, set(), {}, negative_group, 1, page_size=export_size)} if export_size is not None else {}), "completed": 0, "drafts": 0, "returns": {}, "negative": {}, "negative_outcomes": [],
                "negative_summary": dict(all=0, handled=0, covered=0, remaining=0, percent=None),
                "work_in_period": {"completed_later": 0, "follow_ups": 0},
                "unique_linked_reviews": 0,
                "operation_count": 0, "operation_amount_kopecks": 0,
                "employees": [], "reviews": {}, "products": []}
    query = select(ManagerReport).where(
        ManagerReport.account_id.in_(ids), ManagerReport.excluded_from_statistics.is_(False),
    )
    if not get_settings().demo_mode:
        query = query.join(Chat, (Chat.id == ManagerReport.chat_id) & (
            Chat.account_id == ManagerReport.account_id)).where(Chat.is_demo.is_(False))
    outcome_rows = db.scalars(query).all()
    if date_from:
        query = query.where(ManagerReport.report_date >= date_from)
    if date_to:
        query = query.where(ManagerReport.report_date <= date_to)
    rows = db.scalars(query).all()
    credit = ReportAttribution(db, ids, date_to)
    complete = [row for row in rows if credit.status(row) == "complete"]
    channels = {key: {"count": 0, "amount_kopecks": 0} for key in OPERATION_LABELS}
    negatives = {}
    employees: dict[tuple[str, int | None], dict] = {}
    products: dict[tuple[str, str], dict] = {}
    from types import SimpleNamespace
    # Only IDs referenced by actual outcomes are needed for result attribution.
    wanted = {(row.account_id, credit.outcome(row)[0]) for row in outcome_rows if credit.status(row) == "complete"}
    saved_review_keys, key_map, all_events = set(), {}, []
    review_count = rated_count = rating_sum = 0
    undated_reviews = supplements = temporarily_hidden_reviews = 0
    rating_counts = dict.fromkeys(range(1, 6), 0)
    rating_trend = {}
    answers = Counter()
    for original, current, child, hits in review_event_units(db, ids, date_to):
        key = original.account_id, original.feedback_id
        for row in (original, current):
            ref = row.account_id, row.feedback_id
            if ref in wanted:
                key_map[ref] = key
                saved_review_keys.add(key)
        if hits:
            # Unknown time has priority, then the earliest exact observation.
            first = min(hits, key=lambda e: (e.negative_at is not None, _utc(e.negative_at) if e.negative_at else None))
            view = SimpleNamespace(account_id=original.account_id, feedback_id=original.feedback_id,
                nm_id=current.nm_id or original.nm_id, rating=current.rating,
                status_code=current.status_code, status_explicit=current.status_explicit)
            event = SimpleNamespace(negative_at=first.negative_at, negative_rating=first.negative_rating,
                                    applied_threshold=first.applied_threshold)
            all_events.append((view, event))
        if negative_group and export_size is None:
            continue
        day = business_day(original.review_created_at)
        undated_reviews += int(day is None)
        supplements += int(child is not None and in_period(business_day(child.review_created_at), date_from, date_to))
        if not in_period(day, date_from, date_to):
            continue
        review_count += 1
        answers[review_answer_state(current, current.raw_json)] += 1
        temporarily_hidden_reviews += int(bool(current.status_explicit and current.status_code == "temporarily_hidden"))
        rating = current.rating
        if rating is not None and 1 <= rating <= 5:
            rated_count += 1
            rating_sum += rating
            if rating in rating_counts:
                rating_counts[rating] += 1
            if day is not None:
                week = (day - timedelta(days=day.weekday())).isoformat()
                point = rating_trend.setdefault(week, {"week_start": week, "count": 0, "sum": 0})
                point["count"] += 1
                point["sum"] += rating
    has_answer_data = review_count > answers["unknown"]
    events = [(row, event) for row, event in all_events
              if in_period(business_day(event.negative_at), date_from, date_to)]
    negative_reviews = {(row.account_id, row.feedback_id) for row, _ in events}
    negative_dates = {(row.account_id, row.feedback_id): event.negative_at for row, event in all_events}
    latest_result_by_review, undated_outcomes = credit.period_outcomes(
        db, outcome_rows, saved_review_keys, date_from, date_to, key_map=key_map)
    all_outcomes = credit.unique_outcomes(db, outcome_rows, saved_review_keys, key_map=key_map)
    checks = credit.replacement_checks
    def eligible(key, fact):
        at = negative_dates.get(key)
        return at is not None and (not fact[2][0] or _utc(at) <= fact[2][1])
    covered_review_keys = {key for key, fact in latest_result_by_review.items()
                          if eligible(key, fact) and is_final(fact[0], fact[3], checks)}
    incoming_covered_keys = {key for key, fact in all_outcomes.items()
                            if key in negative_reviews and eligible(key, fact) and is_final(fact[0], fact[3], checks)
                            and (date_to is None or fact[2][0])}
    negative_details = None
    if negative_group:
        period_result = negative_group in {"handled", "covered"}
        negative_details = negative_page_data(all_events if period_result else events, outcome_rows,
                                  latest_result_by_review if period_result else all_outcomes,
                                  covered_review_keys if period_result else incoming_covered_keys, checks,
                                  negative_group, negative_page, result_dates=period_result, page_size=export_size or 20)
        if export_size is None:
            return negative_details
    for row, _ in events:
        if not row.nm_id:
            continue
        key = (row.account_id, row.nm_id)
        item = products.setdefault(key, {"account_id": row.account_id, "nm_id": row.nm_id,
                                         "negative_reviews": 0, "f12_claims": 0, "reported_returns": 0,
                                         "operation_count": 0, "reported_amount_kopecks": 0})
        item["negative_reviews"] += 1
    for claim in db.scalars(select(ReturnSnapshot).where(ReturnSnapshot.account_id.in_(ids))):
        try:
            raw = json.loads(claim.raw_json or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        nm_id = raw.get("nmID")
        if not isinstance(nm_id, (str, int)) or not str(nm_id).strip():
            continue
        if not in_period(business_day(raw.get("dt")), date_from, date_to):
            continue
        key = (claim.account_id, str(nm_id).strip())
        item = products.setdefault(key, {"account_id": claim.account_id, "nm_id": key[1],
                                         "negative_reviews": 0, "f12_claims": 0, "reported_returns": 0,
                                         "operation_count": 0, "reported_amount_kopecks": 0})
        item["f12_claims"] += 1
    def employee_row(account_id, uid):
        return employees.setdefault((account_id, uid), {"account_id": account_id, "employee_id": uid,
            "name": credit.name(uid), "completed_reports": 0, "returns_in_lk": 0, "returns_outside_lk": 0,
            "reported_amount_kopecks": 0, "returns_with_amount": 0, "operation_count": 0, "review_results_with_id": 0})

    for row in complete:
        employee_row(row.account_id, credit.report_worker(row))["completed_reports"] += 1
    negative_counts = {}
    for key, (result, uid, _, _) in latest_result_by_review.items():
        negatives[result] = negatives.get(result, 0) + 1
        if eligible(key, latest_result_by_review[key]):
            negative_counts[result] = negative_counts.get(result, 0) + 1
        employee_row(key[0], uid)["review_results_with_id"] += 1
    # Actual payments are separate rows. A report's old single-return fields
    # are represented by one migrated legacy operation, never added again here.
    finance_query = select(ManagerReportOperation, ManagerReport, report_article()).select_from(ManagerReportOperation).join(
        ManagerReport, ManagerReport.id == ManagerReportOperation.report_id,
    ).join(
        Chat, (Chat.id == ManagerReport.chat_id) & (Chat.account_id == ManagerReport.account_id),
    ).where(ManagerReportOperation.account_id.in_(ids),
            ManagerReport.account_id == ManagerReportOperation.account_id,
            ManagerReportOperation.voided_at.is_(None),
            ManagerReport.excluded_from_statistics.is_(False))
    if not get_settings().demo_mode:
        finance_query = finance_query.where(Chat.is_demo.is_(False))
    if date_from:
        finance_query = finance_query.where(ManagerReportOperation.operation_date >= date_from)
    if date_to:
        finance_query = finance_query.where(ManagerReportOperation.operation_date <= date_to)
    finance_rows = db.execute(finance_query).all()
    for operation, report, article in finance_rows:
        channel = channels.get(operation.operation_type)
        if channel is None:
            continue
        channel["count"] += 1
        channel["amount_kopecks"] += operation.amount_kopecks
        employee = employee_row(report.account_id, credit.operation_authors.get(operation.id))
        employee["reported_amount_kopecks"] += operation.amount_kopecks
        employee["operation_count"] += 1
        if operation.operation_type in RETURN_TYPES:
            employee[f"returns_{operation.operation_type}"] += 1
            employee["returns_with_amount"] += 1
        if article:
            key = (report.account_id, article)
            item = products.setdefault(key, {"account_id": report.account_id, "nm_id": article,
                                             "negative_reviews": 0, "f12_claims": 0, "reported_returns": 0,
                                             "operation_count": 0, "reported_amount_kopecks": 0})
            if operation.operation_type in RETURN_TYPES:
                item["reported_returns"] += 1
            item["operation_count"] += 1
            item["reported_amount_kopecks"] += operation.amount_kopecks
    # Без точной связи с отзывом нельзя считать уникальные перекрытия негатива.
    unique_review_keys = set(latest_result_by_review)
    covered_negative = len(covered_review_keys)
    incoming_covered = len(incoming_covered_keys)
    # Группируем по дате публикации отзыва, а не по дате его загрузки в CRM.
    # Без даты WB отзыв не попадает в график: иначе импорт выглядел бы как всплеск негатива.
    trend: dict[str, dict] = {}
    for row, event in events:
        event_day = business_day(event.negative_at)
        if event_day is None:
            continue
        key = (event_day - timedelta(days=event_day.weekday())).isoformat()
        point = trend.setdefault(key, {"week_start": key, "incoming": 0, "covered_reported": 0})
        point["incoming"] += 1
    for key in covered_review_keys:
        rank = latest_result_by_review[key][2]
        if not rank[0]:
            continue
        result_day = business_day(rank[1])
        week = (result_day - timedelta(days=result_day.weekday())).isoformat()
        trend.setdefault(week, {"week_start": week, "incoming": 0, "covered_reported": 0})["covered_reported"] += 1
    operation_count = sum(channel["count"] for channel in channels.values())
    operation_amount = sum(channel["amount_kopecks"] for channel in channels.values())
    return {
        **({"negative_records": negative_details} if export_size is not None else {}),
        "completed": len(complete), "drafts": len(rows) - len(complete),
        "work_in_period": credit.period_work(date_from),
        "returns": channels, "negative": negatives,
        "negative_summary": dict(all=len(negative_reviews),
                                 handled=sum(eligible(key, fact) for key, fact in latest_result_by_review.items()),
                                 covered=covered_negative, remaining=len(negative_reviews) - incoming_covered,
                                 incoming_covered=incoming_covered, undated_outcomes=undated_outcomes,
                                 percent=round(100 * incoming_covered / len(negative_reviews), 1) if negative_reviews else None),
        "negative_outcomes": [
            {"code": code, "label": label, "reported": negatives.get(code, 0),
             "incoming_negative": negative_counts.get(code, 0), "counts_as_final": code in FINAL_REPORTED_NEGATIVE_RESULTS,
             "covered_count": sum(latest_result_by_review[key][0] == code for key in covered_review_keys)}
            for code, label in REPORT_OUTCOME_LABELS.items() if code in REPORTED_NEGATIVE_RESULTS
        ],
        "operation_count": operation_count, "operation_amount_kopecks": operation_amount,
        "unique_linked_reviews": len(unique_review_keys),
        "reviews": {"saved": review_count, "supplements": supplements, "rated": rated_count, "negative": len(negative_reviews),
                    "answered": answers["answered"], "unanswered": answers["unanswered"],
                    "rating_only": answers["rating_only"], "answer_unknown": answers["unknown"],
                    "undated_all": undated_reviews,
                    "temporarily_hidden_explicit": temporarily_hidden_reviews,
                    "average_rating": round(rating_sum / rated_count, 2) if rated_count else None,
                    "answer_percent": round(100 * answers["answered"] / review_count, 1) if has_answer_data else None,
                    "unanswered_percent": round(100 * answers["unanswered"] / review_count, 1) if has_answer_data else None,
                    "rating_counts": rating_counts, "covered_negative_reported": covered_negative,
                    "coverage_percent": round(100 * incoming_covered / len(negative_reviews), 1) if negative_reviews else None},
        "negative_trend": [trend[key] for key in sorted(trend)[-12:]],
        "negative_reasons": reason_breakdown(db, negative_reviews),
        "rating_trend": [{"week_start": key, "count": rating_trend[key]["count"],
                          "average": round(rating_trend[key]["sum"] / rating_trend[key]["count"], 2)}
                         for key in sorted(rating_trend)[-12:]],
        "products": sorted(products.values(), key=lambda item: (-item["negative_reviews"], -item["f12_claims"], -item["reported_amount_kopecks"], item["account_id"], item["nm_id"]))[:30],
        "employees": sorted(employees.values(), key=lambda item: (-item["completed_reports"], item["account_id"], item["name"])),
        "scope": (
            "Границы дней и недель указаны по Москве. Оценки относятся к дате публикации WB. "
            "Доли ответов рассчитываются от всех отзывов периода по последним известным данным. "
            "Отзывы с неизвестным статусом ответа учитываются отдельно. Поступление негатива учитывается по порогу "
            "кабинета на дату первой подтверждённой низкой оценки. При позднем снижении берётся дата наблюдения. "
            "События без даты входят в итог за всё время. У заявок F12 берётся дата заявки WB. "
            "Перекрытие учитывает окончательный исход, указанный сотрудником по точному ID негативного отзыва. "
            "Временное скрытие учитывается как промежуточный исход. «Сгенерирован» учитывается только с проверенным ID нового отзыва на тот же товар. "
            "При нескольких отчётах с одним ID отзыва учитывается последний подтверждённый исход. "
            "Влияние на рейтинг WB оценивается отдельно. " + ATTRIBUTION_NOTE + " "
            "Расходы учитываются по датам проведённых операций. Перенесённые операции с неизвестной датой входят в итог за всё время."
        ),
    }
