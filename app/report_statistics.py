"""Shared filtering for reports deliberately kept outside report statistics."""
from __future__ import annotations

from sqlalchemy import select, union_all
from sqlalchemy.orm import Session

from .config import get_settings
from .models import Chat, ManagerReport, ManagerReportOperation


def excluded_review_keys(db: Session, account_ids) -> set[tuple[str, str]]:
    report, operation = ManagerReport, ManagerReportOperation
    # A hidden demo chat or an inconsistent cabinet link cannot remove a real
    # review from live summaries, including via its replacement or payments.
    chat = select(Chat.id).where(Chat.id == report.chat_id, Chat.account_id == report.account_id)
    if not get_settings().demo_mode:
        chat = chat.where(Chat.is_demo.is_(False))
    scope = (report.account_id.in_(account_ids), report.excluded_from_statistics.is_(True), chat.exists())
    queries = (
        select(report.account_id, report.review_feedback_id).where(
            *scope, report.review_feedback_id.is_not(None),
        ),
        select(report.account_id, report.replacement_feedback_id).where(
            *scope, report.replacement_feedback_id.is_not(None),
        ),
        select(operation.account_id, operation.review_feedback_id).join(
            report, (report.id == operation.report_id) & (report.account_id == operation.account_id),
        ).where(
            *scope, operation.review_feedback_id.is_not(None),
        ),
    )
    return {(account, feedback_id) for account, feedback_id in db.execute(union_all(*queries))}


def exclude_linked_review_units(units, excluded_keys):
    if not excluded_keys:
        return units
    return [
        unit for unit in units
        if not any((row.account_id, row.feedback_id) in excluded_keys
                   for row in unit if row is not None)
    ]



def review_event_units(db, accounts, date_to=None):
    """Keep both ends of a review together; never retain the full review archive."""
    from itertools import islice
    from .review_units import review_units
    from .negative_events import incoming_events

    excluded = excluded_review_keys(db, accounts)
    stream = review_units(db, accounts, lightweight=True)
    while batch := list(islice(stream, 384)):
        units = exclude_linked_review_units(batch, excluded)
        rows = [r for original, _, child in units for r in (original, child) if r is not None]
        negative = {r.id: fact for r, fact in incoming_events(db, rows, None, date_to)}
        for original, current, child in units:
            hits = [negative[r.id] for r in (original, child) if r is not None and r.id in negative]
            yield original, current, child, hits
