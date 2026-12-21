"""Regression checks for bounded analytics on a multi-cabinet archive."""
from datetime import datetime
import json

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import response_cache
from app.database import Base
from app.models import Account, ReviewSnapshot, ReviewRatingAssessment


def test_slow_calculation_is_reused_after_completion(monkeypatch):
    from types import SimpleNamespace
    db = SimpleNamespace(get_bind=lambda: SimpleNamespace(url="sqlite:///memory-test"))
    now = [0]
    calls = []
    monkeypatch.setattr(response_cache, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def compute():
        now[0] += 180
        calls.append(True)
        return len(calls)

    for revision, expected in (("x", 1), ("x", 1), ("y", 2)):
        value = response_cache.get_or_compute(db, ("report_summary", "test"), ["a"], compute, current=revision)
        assert value == expected


def test_batched_counts_and_pagination_across_cabinets(two_synthetic_accounts, monkeypatch):
    from app import negative_events, product_analytics, reporting, analytics_overview
    from app.analytics_overview import Window

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sizes = []
    lookup = negative_events.incoming_events

    def track(session, reviews, start, end):
        sizes.append(len(reviews))
        return lookup(session, reviews, start, end)

    monkeypatch.setattr(negative_events, "incoming_events", track)
    when = datetime(2026, 12, 1)
    accounts = ["zhelezoglo", "darashina"]
    with Session(engine, autoflush=False) as db:
        for acc in accounts:
            db.add(Account(id=acc, name=acc, token_env="TEST"))
            for i in range(1100):
                raw = {"parentFeedbackId": "id0000"} if i == 1099 else {}
                db.add(ReviewSnapshot(account_id=acc, feedback_id=f"id{i:04d}", nm_id="123",
                                      rating=1 if i == 0 else 5, review_created_at=when,
                                      last_seen_at=when, raw_json=json.dumps(raw)))
        db.flush()
        for row in db.query(ReviewSnapshot):
            low = row.rating == 1
            db.add(ReviewRatingAssessment(review_id=row.id, last_rating=row.rating, last_observed_at=when,
                                          negative_at=when if low else None, negative_rating=1 if low else None,
                                          applied_threshold=3 if low else None))
        db.commit()
        data = reporting.report_summary(db, "all")
        assert data["reviews"]["saved"] == 2198
        assert data["reviews"]["rated"] == 2198
        assert data["reviews"]["supplements"] == data["reviews"]["negative"] == 2
        assert data["reviews"]["average_rating"] == 5
        assert max(sizes) <= 768 and len(sizes) >= 6
        span = Window(None, None)
        page = analytics_overview.overview_records(db, accounts, span, "reviews", 2, 20)
        assert page["total"] == 2198
        want = [f"id{i:04d}" for i in range(1078, 1058, -1)]
        assert [x["source_id"] for x in page["items"]] == want
        facts = product_analytics.product_analytics(db, "all", page=2, page_size=20, source_kind="review")
        assert facts["sources"]["total"] == 2198
        assert [x["feedback_id"] for x in facts["sources"]["items"]] == want
    engine.dispose()
