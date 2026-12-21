"""Repeat work on an already completed chat report; the original report remains a fact."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import ManagerReport, ManagerReportRevision, Message
from .report_operations import record_revision


def as_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def follow_up_payload(report: ManagerReport) -> dict:
    return {
        "pending": bool(report.follow_up_pending),
        "message_id": report.follow_up_message_id,
        "received_at": as_utc(report.follow_up_received_at).isoformat() if report.follow_up_received_at else None,
    }


def _legacy_completion_times(db: Session, account_id: str, reports) -> dict:
    ids = [r.id for r in reports if r.follow_up_handled_at is None]
    if not ids:
        return {}
    rows = db.execute(select(
        ManagerReportRevision.report_id, ManagerReportRevision.created_at, ManagerReportRevision.changes_json,
    ).where(ManagerReportRevision.account_id == account_id, ManagerReportRevision.report_id.in_(ids),
            ManagerReportRevision.event == "report_edited").order_by(ManagerReportRevision.id))
    dates = {}
    for report_id, stamp, raw in rows:
        try:
            diff = json.loads(raw)
        except (ValueError, TypeError):
            continue
        change = diff.get("status") if isinstance(diff, dict) else None
        if isinstance(change, dict) and change.get("after") == "complete" and change.get("before") != "complete":
            dates[report_id] = max(stamp, dates.get(report_id, stamp))
    return dates


def open_report_follow_ups(db: Session, account_id: str, latest: dict[int, Message]) -> None:
    # Called inside the same short write transaction that inserts the messages.
    # Retain only the latest confirmed buyer message per chat in this batch.
    chat_ids = list(latest)
    for offset in range(0, len(chat_ids), 500):
        reports = db.scalars(select(ManagerReport).where(
            ManagerReport.account_id == account_id, ManagerReport.status == "complete",
            ManagerReport.chat_id.in_(chat_ids[offset:offset + 500]),
        ).execution_options(populate_existing=True)).all()
        legacy = _legacy_completion_times(db, account_id, reports)
        for report in reports:
            msg = latest[report.chat_id]
            # With no surviving completion revision use the last edit conservatively.
            handled = report.follow_up_handled_at or legacy.get(report.id) or report.updated_at
            at = as_utc(msg.occurred_at)
            if handled is None or at <= as_utc(handled):
                continue
            if report.follow_up_received_at and (at, msg.id) <= (
                as_utc(report.follow_up_received_at), report.follow_up_message_id or 0
            ):
                continue
            prior = follow_up_payload(report)
            event = "report_follow_up_updated" if prior["pending"] else "report_follow_up_opened"
            report.follow_up_handled_at = handled
            report.follow_up_message_id = msg.id
            report.follow_up_received_at = at
            report.follow_up_pending = True
            record_revision(db, report, event, prior, follow_up_payload(report),
                            event_key=f"follow-up:{msg.id}", actor_name="CRM")
