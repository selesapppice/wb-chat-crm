"""Fact-only report operations and append-only correction history.

Old single-return fields are copied once into an explicitly dated-unknown
legacy operation. The report date is never invented as a payment date.
"""

from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import ManagerReport, ManagerReportOperation, ManagerReportRevision, utcnow


OPERATION_LABELS = {
    "in_lk": "Возврат через ЛК", "outside_lk": "Возврат вне ЛК",
    "partial_compensation": "Частичная компенсация", "write_off": "Списание",
    "reverse_logistics": "Обратная логистика", "replacement": "Замена товара",
    "other_expense": "Другой расход",
}
RETURN_TYPES = {"in_lk", "outside_lk"}

REPORT_FIELDS = (
    "employee_name", "report_date", "nm_id", "product_name", "return_channel",
    "return_request_number", "amount_kopecks", "comment", "negative_result",
    "review_feedback_id", "replacement_feedback_id", "status", "excluded_from_statistics",
)
OPERATION_FIELDS = (
    "operation_date", "operation_type", "amount_kopecks",
    "return_request_number", "order_rid", "review_feedback_id", "purpose",
    "source", "voided_at",
)


def report_snapshot(row: ManagerReport) -> dict:
    value = {key: getattr(row, key) for key in REPORT_FIELDS}
    value["report_date"] = value["report_date"].isoformat() if value["report_date"] else None
    value["return_phone_present"] = bool(row.return_phone)
    return value


def operation_snapshot(row: ManagerReportOperation) -> dict:
    value = {key: getattr(row, key) for key in OPERATION_FIELDS}
    for key in ("operation_date", "voided_at"):
        value[key] = value[key].isoformat() if value[key] else None
    value["return_phone_present"] = bool(row.return_phone)
    return value


def record_revision(
    db: Session, report: ManagerReport, event: str,
    before: dict | None, after: dict | None,
    *, operation: ManagerReportOperation | None = None,
    event_key: str | None = None, phone_changed: bool = False,
    actor_user_id: int | None = None, actor_name: str | None = None,
) -> bool:
    if before == after and not phone_changed:
        return False
    changed = {
        key: {"before": before.get(key) if before else None,
              "after": after.get(key) if after else None}
        for key in sorted(set(before or {}) | set(after or {}))
        if (before.get(key) if before else None) != (after.get(key) if after else None)
    }
    if phone_changed:
        changed["return_phone"] = {"changed": True, "value_hidden": True}
    db.add(ManagerReportRevision(
        account_id=report.account_id, report_id=report.id,
        operation_id=operation.id if operation else None,
        event=event, event_key=event_key,
        changes_json=json.dumps(changed, ensure_ascii=False),
        # Only the authenticated session may supply these; never use the
        # editable employee_name field as an identity.
        actor_user_id=actor_user_id, actor_name=actor_name, created_at=utcnow(),
    ))
    return True


def legacy_operation(db: Session, report: ManagerReport) -> ManagerReportOperation | None:
    return db.scalar(select(ManagerReportOperation).where(
        ManagerReportOperation.report_id == report.id,
        ManagerReportOperation.client_key == f"legacy-report:{report.id}",
    ))


def sync_legacy_operation(db: Session, report: ManagerReport, *, event: str,
                          actor_user_id: int | None = None, actor_name: str | None = None) -> bool:
    """Keep the old form working; exactly one operation mirrors its finance fields."""
    if report.status != "complete":
        return False
    row = legacy_operation(db, report)
    has_fact = (report.return_channel in RETURN_TYPES and
                report.amount_kopecks is not None)
    if row is None and not has_fact:
        return False
    if row is None:
        row = ManagerReportOperation(
            report_id=report.id, account_id=report.account_id,
            client_key=f"legacy-report:{report.id}", source="legacy_report",
            operation_date=None, operation_type=report.return_channel,
            amount_kopecks=report.amount_kopecks,
            return_request_number=report.return_request_number,
            return_phone=report.return_phone,
        )
        db.add(row)
        db.flush()
        return record_revision(db, report, event, None, operation_snapshot(row), operation=row,
                               event_key=f"legacy-operation:{report.id}" if event == "legacy_import" else None,
                               actor_user_id=actor_user_id, actor_name=actor_name)
    before = operation_snapshot(row)
    old_phone = row.return_phone
    if has_fact:
        row.operation_type = report.return_channel
        row.amount_kopecks = report.amount_kopecks
        row.return_request_number = report.return_request_number
        row.return_phone = report.return_phone
        row.voided_at = None
    elif row.voided_at is None:
        row.voided_at = utcnow()
    after = operation_snapshot(row)
    changed = record_revision(db, report, event, before, after, operation=row,
                              phone_changed=old_phone != row.return_phone,
                              actor_user_id=actor_user_id, actor_name=actor_name)
    if changed:
        row.updated_at = utcnow()
    return changed


def backfill_report_history(db: Session) -> tuple[int, int]:
    """Idempotent local migration for reports that predate multiple operations."""
    baselines = operations = 0
    for report in db.scalars(select(ManagerReport).order_by(ManagerReport.id)).all():
        exists = db.scalar(select(ManagerReportRevision.id).where(
            ManagerReportRevision.report_id == report.id,
            ManagerReportRevision.event_key == "legacy-baseline",
        ))
        if exists is None:
            baselines += int(record_revision(db, report, "legacy_baseline", None,
                                             report_snapshot(report), event_key="legacy-baseline"))
        if report.status == "complete" and legacy_operation(db, report) is None:
            operations += int(sync_legacy_operation(db, report, event="legacy_import"))
    return baselines, operations
