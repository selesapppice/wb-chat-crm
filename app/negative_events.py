"""Account for the first negative rating observed on each saved review."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, load_only

from .analytics_calendar import business_day, in_period
from .models import ReviewRatingAssessment, ReviewSnapshot, ReviewVersion
from .negative_feedback import threshold_at


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _observe(db, review, fact, rating, observed_at, *, earlier_unknown_rating=False):
    if type(rating) is not int or not 1 <= rating <= 5 or observed_at is None:
        return fact
    observed_at = _utc(observed_at)
    if fact is not None and observed_at < _utc(fact.last_observed_at):
        return fact
    first = fact is None
    if first:
        fact = ReviewRatingAssessment(review_id=review.id)
    elif fact.last_rating == rating or fact.negative_rating is not None:
        fact.last_observed_at = observed_at
        fact.last_rating = rating
        return fact

    # WB publication is the established date for the first known rating.
    # If an earlier saved version had no rating, the later known rating cannot
    # be projected back onto publication; use its observed time instead.
    event_at, basis = observed_at, "rating_observed"
    if first:
        event_at, basis = review.review_created_at, "publication"
        if event_at is None:
            basis = "unknown"
        elif earlier_unknown_rating:
            event_at, basis = observed_at, "first_rating_observed"
    applied = threshold_at(db, review.account_id, event_at or observed_at)
    if rating <= applied:
        fact.negative_rating = rating
        fact.applied_threshold = applied
        fact.negative_at = event_at
        fact.date_basis = basis
    fact.last_rating = rating
    fact.last_observed_at = observed_at
    return fact


def observe_rating(db: Session, review: ReviewSnapshot, rating: int | None, observed_at: datetime):
    if type(rating) is not int or not 1 <= rating <= 5:
        return
    existing = db.get(ReviewRatingAssessment, review.id)
    earlier_unknown = existing is None and db.scalar(select(ReviewVersion.id).where(
        ReviewVersion.review_id == review.id, ReviewVersion.rating.is_(None),
        ReviewVersion.captured_at < _utc(observed_at),
    ).limit(1)) is not None
    fact = _observe(db, review, existing, rating, observed_at, earlier_unknown_rating=earlier_unknown)
    if fact is not None and existing is None:
        db.add(fact)
        db.flush([fact])


def reconcile_earlier_rating(db: Session, review: ReviewSnapshot,
                             rating: int | None, observed_at: datetime) -> None:
    """Fill a missing negative from a late older F12 fact without changing the present.

    Only this review's version history is replayed. An existing negative event
    stays immutable until an explicit correction rule is agreed.
    """
    if type(rating) is not int or not 1 <= rating <= 5:
        return
    existing = db.get(ReviewRatingAssessment, review.id)
    if existing is not None and existing.negative_rating is not None:
        return
    timeline = [(captured_at, value, version_id) for version_id, value, captured_at in db.execute(
        select(ReviewVersion.id, ReviewVersion.rating, ReviewVersion.captured_at).where(
            ReviewVersion.review_id == review.id,
        )
    ) if captured_at is not None]
    timeline.append((observed_at, rating, 0))
    timeline.sort(key=lambda item: (_utc(item[0]), item[2]))
    candidate = None
    earlier_unknown = False
    for captured_at, value, _ in timeline:
        if type(value) is not int or not 1 <= value <= 5:
            if candidate is None:
                earlier_unknown = True
            continue
        candidate = _observe(db, review, candidate, value, captured_at,
                             earlier_unknown_rating=earlier_unknown)
    if candidate is None or candidate.negative_rating is None:
        return
    if existing is None:
        existing = ReviewRatingAssessment(
            review_id=review.id,
            last_rating=review.rating if type(review.rating) is int else candidate.last_rating,
            last_observed_at=review.last_seen_at or candidate.last_observed_at,
        )
        db.add(existing)
    existing.negative_rating = candidate.negative_rating
    existing.applied_threshold = candidate.applied_threshold
    existing.negative_at = candidate.negative_at
    existing.date_basis = candidate.date_basis


def _assess_missing(db, reviews):
    # Chunked to respect SQLite's limit on query parameters. Only the small
    # rating history is needed. Review text and media never enter the calculation.
    for offset in range(0, len(reviews), 400):
        batch = reviews[offset:offset + 400]
        history = defaultdict(list)
        versions = select(ReviewVersion.review_id, ReviewVersion.rating, ReviewVersion.captured_at).where(
            ReviewVersion.review_id.in_([r.id for r in batch]),
        ).order_by(ReviewVersion.review_id, ReviewVersion.captured_at, ReviewVersion.id)
        for review_id, rating, captured_at in db.execute(versions):
            history[review_id].append((rating, captured_at))
        for review in batch:
            fact = None
            earlier_unknown = False
            for rating, captured_at in history[review.id]:
                if type(rating) is not int or not 1 <= rating <= 5:
                    if fact is None:
                        earlier_unknown = True
                    continue
                fact = _observe(db, review, fact, rating, captured_at,
                                earlier_unknown_rating=earlier_unknown)
            # The current value can follow a repeated content hash for which
            # the version repository intentionally keeps only one copy.
            if fact is None or fact.last_rating != review.rating:
                fact = _observe(db, review, fact, review.rating, review.last_seen_at,
                                earlier_unknown_rating=earlier_unknown)
            if fact is not None:
                yield review, fact


def backfill_negative_events(db: Session):
    query = select(ReviewSnapshot).outerjoin(ReviewRatingAssessment).where(
        ReviewRatingAssessment.review_id.is_(None),
    ).options(load_only(ReviewSnapshot.id, ReviewSnapshot.account_id, ReviewSnapshot.review_created_at,
                        ReviewSnapshot.rating, ReviewSnapshot.last_seen_at))
    missing = db.scalars(query).all()
    for _, fact in _assess_missing(db, missing):
        db.add(fact)


def incoming_events(db: Session, reviews, date_from, date_to):
    if not reviews:
        return []
    # Only load assessments requested by this batch (including non-negative
    # ones, so an existing assessment is never mistaken for a missing one).
    facts = {}
    model = ReviewRatingAssessment
    for start in range(0, len(reviews), 800):
        ids = [r.id for r in reviews[start:start + 800]]
        facts.update((row.review_id, row) for row in db.scalars(
            select(model).where(model.review_id.in_(ids))))
    # Supports direct local imports as well. A report request stays read-only.
    for review, fact in _assess_missing(db, [r for r in reviews if r.id not in facts]):
        facts[review.id] = fact
    events = []
    for review in reviews:
        fact = facts.get(review.id)
        if fact is None or fact.negative_rating is None:
            continue
        if not in_period(business_day(fact.negative_at), date_from, date_to):
            continue
        events.append((review, fact))
    return events
