"""First negative rating is a durable event, separate from the current rating."""

import asyncio
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import case_services
from app.config import Settings
from app.database import Base
from app.internal_adapters import _apply_reviews
from app.models import (
    Account, NegativeThresholdChange, ReviewRatingAssessment, ReviewSnapshot,
    ReviewVersion,
)
from app.negative_events import backfill_negative_events, observe_rating
from app.reporting import report_summary


UTC = timezone.utc


def at(day: int, hour: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, tzinfo=UTC)


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return engine, Session(engine, expire_on_commit=False)


def test_threshold_change_does_not_reclassify_repeat_rating_and_raise_keeps_first_fact(two_synthetic_accounts):
    engine, db = _session()
    try:
        db.add_all([
            Account(id="zhelezoglo", name="Железогло", token_env="Z", enabled=True),
            Account(id="darashina", name="Дарашина", token_env="D", enabled=True),
        ])
        db.flush()
        repeated = ReviewSnapshot(account_id="zhelezoglo", feedback_id="repeat-4", rating=4,
                                  review_created_at=at(1))
        changed = ReviewSnapshot(account_id="zhelezoglo", feedback_id="changed", rating=4,
                                 nm_id="100", review_created_at=at(1))
        other = ReviewSnapshot(account_id="darashina", feedback_id="changed", rating=2,
                               nm_id="200", review_created_at=at(2))
        unknown_date = ReviewSnapshot(account_id="zhelezoglo", feedback_id="undated", rating=2,
                                      review_created_at=None)
        db.add_all([repeated, changed, other, unknown_date])
        db.flush()

        observe_rating(db, repeated, 4, at(2))
        observe_rating(db, changed, 4, at(2))
        observe_rating(db, other, 2, at(2))
        db.add(NegativeThresholdChange(account_id="zhelezoglo", previous_threshold=3,
                                       threshold=4, effective_at=at(3), actor_name="Руководитель"))
        db.flush()
        observe_rating(db, repeated, 4, at(4))
        assert db.get(ReviewRatingAssessment, repeated.id).negative_rating is None
        observe_rating(db, changed, 2, at(4))
        changed.rating = 2
        observe_rating(db, changed, 5, at(5))
        changed.rating = 5
        observe_rating(db, unknown_date, 2, at(6))
        db.commit()

        fact = db.get(ReviewRatingAssessment, changed.id)
        assert fact.negative_rating == 2 and fact.applied_threshold == 4
        assert fact.negative_at == at(4).replace(tzinfo=None)
        assert fact.date_basis == "rating_observed" and fact.last_rating == 5
        unknown = db.get(ReviewRatingAssessment, unknown_date.id)
        assert unknown.negative_rating == 2 and unknown.negative_at is None
        assert unknown.date_basis == "unknown"

        z_on_change = report_summary(db, account_id="zhelezoglo", date_from=date(2026, 12, 4),
                                     date_to=date(2026, 12, 4))
        assert z_on_change["reviews"]["negative"] == 1
        assert z_on_change["negative_trend"] == [{"week_start": "2026-11-30", "incoming": 1,
                                                   "covered_reported": 0}]
        assert report_summary(db, account_id="darashina", date_from=date(2026, 12, 4),
                              date_to=date(2026, 12, 4))["reviews"]["negative"] == 0
        assert report_summary(db, account_id="all", date_from=date(2026, 12, 4),
                              date_to=date(2026, 12, 4))["reviews"]["negative"] == 1
        z_all_time = report_summary(db, account_id="zhelezoglo")
        assert z_all_time["reviews"]["negative"] == 2  # changed + undated, never repeated 4
        assert report_summary(db, account_id="zhelezoglo", date_from=date(2026, 12, 6),
                              date_to=date(2026, 12, 6))["reviews"]["negative"] == 0
    finally:
        db.close()
        engine.dispose()


def test_backfill_from_versions_is_idempotent_after_rating_was_raised():
    engine, db = _session()
    try:
        db.add(Account(id="zhelezoglo", name="Железогло", token_env="Z", enabled=True))
        db.flush()
        review = ReviewSnapshot(account_id="zhelezoglo", feedback_id="history", rating=5,
                                review_created_at=at(1), last_seen_at=at(6))
        db.add(review)
        db.flush()
        db.add_all([
            ReviewVersion(review_id=review.id, content_hash="negative", rating=2,
                          captured_at=at(2), source="internal"),
            ReviewVersion(review_id=review.id, content_hash="raised", rating=5,
                          captured_at=at(5), source="official"),
        ])
        db.commit()
        backfill_negative_events(db)
        db.commit()
        assessment = db.get(ReviewRatingAssessment, review.id)
        assert (assessment.negative_rating, assessment.applied_threshold,
                assessment.negative_at, assessment.last_rating) == (2, 3, at(1).replace(tzinfo=None), 5)
        backfill_negative_events(db)
        db.commit()
        assert len(db.scalars(select(ReviewRatingAssessment)).all()) == 1
        assert report_summary(db, account_id="zhelezoglo", date_from=date(2026, 12, 1),
                              date_to=date(2026, 12, 1))["reviews"]["negative"] == 1
        assert report_summary(db, account_id="zhelezoglo", date_from=date(2026, 12, 5),
                              date_to=date(2026, 12, 5))["reviews"]["negative"] == 0
    finally:
        db.close()
        engine.dispose()


def test_late_older_f12_reconciles_missing_negative_without_replacing_current_rating():
    engine, db = _session()
    try:
        db.add(Account(id="zhelezoglo", name="Железогло", token_env="Z", enabled=True))
        db.flush()
        db.add(NegativeThresholdChange(account_id="zhelezoglo", previous_threshold=3,
                                       threshold=4, effective_at=at(4), actor_name="Руководитель"))
        reviews = [
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="known-first", rating=5,
                           review_created_at=at(1), last_seen_at=at(10)),
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="unknown-first", rating=5,
                           review_created_at=at(1), last_seen_at=at(10)),
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="no-publication", rating=5,
                           review_created_at=None, last_seen_at=at(10)),
        ]
        db.add_all(reviews)
        db.flush()
        db.add_all([
            ReviewVersion(review_id=reviews[0].id, content_hash="known-current", rating=5,
                          captured_at=at(10)),
            ReviewVersion(review_id=reviews[1].id, content_hash="unknown-early", rating=None,
                          captured_at=at(2)),
            ReviewVersion(review_id=reviews[1].id, content_hash="unknown-current", rating=5,
                          captured_at=at(10)),
            ReviewVersion(review_id=reviews[2].id, content_hash="undated-early", rating=None,
                          captured_at=at(2)),
            ReviewVersion(review_id=reviews[2].id, content_hash="undated-current", rating=5,
                          captured_at=at(10)),
        ])
        for review in reviews:
            observe_rating(db, review, 5, at(10))
        db.commit()
        old = {review.feedback_id: (review.rating, review.last_seen_at,
                                   db.get(ReviewRatingAssessment, review.id).last_rating,
                                   db.get(ReviewRatingAssessment, review.id).last_observed_at)
               for review in reviews}

        response = {"data": {"feedbacks": [{
            "id": review.feedback_id, "valuation": 2,
            "createdDate": int(at(1).timestamp() * 1000),
            "feedbackInfo": {"rid": f"rid-{review.id}"},
            "productInfo": {"nmId": 100},
        } for review in reviews]}}
        _apply_reviews(db, "zhelezoglo", response, at(5))
        db.commit()
        known = db.get(ReviewRatingAssessment, reviews[0].id)
        unknown = db.get(ReviewRatingAssessment, reviews[1].id)
        undated = db.get(ReviewRatingAssessment, reviews[2].id)
        assert (known.negative_rating, known.applied_threshold, known.negative_at,
                known.date_basis) == (2, 3, at(1).replace(tzinfo=None), "publication")
        assert (unknown.negative_rating, unknown.applied_threshold, unknown.negative_at,
                unknown.date_basis) == (2, 4, at(5).replace(tzinfo=None), "first_rating_observed")
        assert (undated.negative_rating, undated.applied_threshold, undated.negative_at,
                undated.date_basis) == (2, 4, None, "unknown")
        for review in reviews:
            fact = db.get(ReviewRatingAssessment, review.id)
            assert (review.rating, review.last_seen_at, fact.last_rating,
                    fact.last_observed_at) == old[review.feedback_id]

        # A later import of an even older rating cannot rewrite a recorded fact.
        response["data"]["feedbacks"][0]["valuation"] = 1
        _apply_reviews(db, "zhelezoglo", response, at(3))
        db.commit()
        known = db.get(ReviewRatingAssessment, reviews[0].id)
        assert (known.negative_rating, known.negative_at) == (2, at(1).replace(tzinfo=None))
        assert len(db.scalars(select(ReviewRatingAssessment)).all()) == 3
    finally:
        db.close()
        engine.dispose()


def test_first_score_after_unrated_observation_uses_observation_time():
    engine, db = _session()
    try:
        db.add(Account(id="zhelezoglo", name="Железогло", token_env="Z"))
        row = ReviewSnapshot(account_id="zhelezoglo", feedback_id="initially-unrated",
                             review_created_at=at(1))
        db.add(row)
        db.flush()
        db.add(ReviewVersion(review_id=row.id, content_hash="unrated", rating=None, captured_at=at(2)))
        db.add(NegativeThresholdChange(account_id="zhelezoglo", previous_threshold=3,
                                       threshold=4, effective_at=at(3), actor_name="Руководитель"))
        db.flush()
        observe_rating(db, row, 4, at(4))
        db.commit()
        fact = db.get(ReviewRatingAssessment, row.id)
        assert fact.applied_threshold == 4
        assert fact.date_basis == "first_rating_observed"
        assert fact.negative_at.date() == at(4).date()
    finally:
        db.close()
        engine.dispose()


def test_both_review_sources_record_one_initial_negative_fact(monkeypatch):
    class FakeCaseClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def list_feedback_page(self, *, answered, **_):
            if answered:
                return []
            return [{"id": "official", "productValuation": 2, "createdDate": at(1).isoformat(),
                     "productDetails": {"nmId": 100}}]

    monkeypatch.setattr(case_services, "WBCaseClient", FakeCaseClient)
    engine, db = _session()
    try:
        db.add(Account(id="zhelezoglo", name="Железогло", token_env="Z", enabled=True))
        db.commit()
        internal = {"data": {"feedbacks": [{"id": "internal", "valuation": 2,
                                             "createdDate": int(at(1).timestamp() * 1000),
                                             "feedbackInfo": {"rid": "rid-internal"},
                                             "productInfo": {"nmId": 200}}]}}
        _apply_reviews(db, "zhelezoglo", internal, at(2))
        db.commit()
        asyncio.run(case_services.sync_feedback_cache(
            db, Settings(_env_file=None, app_mode="live", feedback_cache_minutes=1),
            "zhelezoglo", "fake-token",
        ))
        rows = db.scalars(select(ReviewSnapshot)).all()
        facts = db.scalars(select(ReviewRatingAssessment)).all()
        assert {row.feedback_id for row in rows} == {"internal", "official"}
        assert len(facts) == 2
        assert all(fact.negative_rating == 2 and fact.applied_threshold == 3 for fact in facts)
        assert all(fact.date_basis == "publication" for fact in facts)
        assert report_summary(db, account_id="zhelezoglo")["reviews"]["negative"] == 2
    finally:
        db.close()
        engine.dispose()
