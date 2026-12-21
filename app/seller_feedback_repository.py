"""Persist only aggregate Seller feedback F/G values, scoped by cabinet and article."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import SellerFeedbackHistory, SellerFeedbackSnapshot


MOSCOW = ZoneInfo("Europe/Moscow")


def _utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _valid_stars(stars, counted_count: int) -> bool:
    return (isinstance(stars, list) and len(stars) == 5
            and all(type(n) is int and n >= 0 for n in stars) and sum(stars) == counted_count)


def read_counted_stars(row) -> list[int] | None:
    """Five counts in star order. Legacy observations do not contain a histogram."""
    if not row.counted_stars_json:
        return None
    try:
        values = json.loads(row.counted_stars_json)
    except (ValueError, TypeError):
        return None
    return values if _valid_stars(values, row.counted_count) else None


def _append_history(db: Session, row: SellerFeedbackSnapshot) -> bool:
    if not row.complete or row.observed_at is None:
        return False
    observed_at = row.observed_at
    # SQLite returns naive DateTime values; the CRM stores timestamps in UTC.
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=timezone.utc)
    day = observed_at.astimezone(MOSCOW).date().isoformat()
    existing = db.scalar(select(SellerFeedbackHistory).where(
        SellerFeedbackHistory.account_id == row.account_id,
        SellerFeedbackHistory.nm_id == row.nm_id,
        SellerFeedbackHistory.observed_day == day,
        SellerFeedbackHistory.total_count == row.total_count,
        SellerFeedbackHistory.counted_count == row.counted_count,
    ))
    if existing is not None:
        # A -> B -> A within one day: the daily chart must end on A.
        if _utc(existing.observed_at) < _utc(observed_at):
            existing.observed_at = observed_at
            existing.pages = row.pages
            existing.counted_stars_json = row.counted_stars_json
        elif (_utc(existing.observed_at) == _utc(observed_at) and existing.counted_stars_json is None
              and row.counted_stars_json is not None):
            existing.counted_stars_json = row.counted_stars_json
        return False
    db.add(SellerFeedbackHistory(
        account_id=row.account_id, nm_id=row.nm_id, observed_day=day,
        observed_at=observed_at, total_count=row.total_count,
        counted_count=row.counted_count, counted_stars_json=row.counted_stars_json, pages=row.pages, source=row.source,
    ))
    db.flush()
    return True


def backfill_fg_history(db: Session) -> int:
    """Seed one auditable observation from each pre-existing complete snapshot.

    Idempotent on startup; no network access and no raw reviews are read.
    """
    changed = 0
    for row in db.scalars(select(SellerFeedbackSnapshot).where(SellerFeedbackSnapshot.complete.is_(True))):
        changed += int(_append_history(db, row))
    return changed


def upsert_fg_snapshot(
    db: Session,
    account_id: str,
    nm_id: str,
    total_count: int,
    counted_count: int,
    observed_at: datetime,
    pages: int,
    complete: bool,
    source: str = "seller_internal_fetch",
    *, counted_stars: list[int] | None = None,
) -> SellerFeedbackSnapshot:
    """Store a completed F/G walk without raw feedbacks or session credentials.

    An incomplete walk never replaces an existing complete result. The caller
    owns the transaction so a batch can be committed atomically.
    """
    if not account_id or not nm_id or not str(nm_id).isdigit():
        raise ValueError("account_and_numeric_nm_id_required")
    if any(type(value) is not int for value in (total_count, counted_count, pages)):
        raise ValueError("fg_counters_must_be_integers")
    if total_count < 0 or counted_count < 0 or counted_count > total_count or pages < 0:
        raise ValueError("fg_counter_invariant_failed")
    if type(complete) is not bool or not isinstance(observed_at, datetime):
        raise ValueError("fg_observation_invalid")
    if source != "seller_internal_fetch":
        raise ValueError("fg_source_invalid")
    if counted_stars is not None and (not complete or not _valid_stars(counted_stars, counted_count)):
        raise ValueError("fg_histogram_invalid")

    # Concurrent collectors decide which observation is latest under the same SQLite write lock.
    if db.get_bind().dialect.name == "sqlite":
        connection = db.connection()
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
    row = db.scalar(select(SellerFeedbackSnapshot).where(
        SellerFeedbackSnapshot.account_id == account_id,
        SellerFeedbackSnapshot.nm_id == str(nm_id),
    ).execution_options(populate_existing=True))
    histogram = json.dumps(counted_stars, separators=(",", ":")) if counted_stars is not None else None
    if row is None:
        row = SellerFeedbackSnapshot(account_id=account_id, nm_id=str(nm_id))
        db.add(row)
    elif row.complete and not complete:
        return row
    elif row.complete == complete and row.observed_at and _utc(row.observed_at) > _utc(observed_at):
        if complete:
            _append_history(db, SellerFeedbackSnapshot(
                account_id=account_id, nm_id=str(nm_id), total_count=total_count, counted_count=counted_count,
                counted_stars_json=histogram, pages=pages, source=source, complete=True, observed_at=observed_at))
        return row
    elif row.complete and row.observed_at and _utc(row.observed_at) == _utc(observed_at):
        if row.total_count != total_count or row.counted_count != counted_count:
            raise ValueError("fg_conflicting_observation")
        previous = read_counted_stars(row)
        if previous is not None:
            if counted_stars is not None and counted_stars != previous:
                raise ValueError("fg_conflicting_observation")
            histogram = row.counted_stars_json

    row.total_count = total_count
    row.counted_count = counted_count
    row.counted_stars_json = histogram
    row.pages = pages
    row.complete = complete
    row.source = source
    row.observed_at = _utc(observed_at)
    db.flush()
    if complete:
        _append_history(db, row)
    return row
