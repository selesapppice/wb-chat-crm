"""The report and analytics drill-down must count the same local records."""

from datetime import date, datetime, timedelta, timezone
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.analytics_calendar import business_day
from app.analytics_overview import Window, overview, overview_records
from app.database import Base
from app.models import Account, ReturnSnapshot, ReviewRatingAssessment, ReviewSnapshot
from app.product_analytics import product_analytics
from app.reporting import report_summary
from app.review_answer_evidence import EVIDENCE_KEY


A = "zhelezoglo"
MONDAY = date(2026, 12, 7)
MIDNIGHT = datetime(2026, 12, 6, 21)  # midnight Monday in Moscow, stored as UTC in SQLite


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            session.add(Account(id=A, name="Тест", token_env="TEST"))
            session.commit()
            yield session
    finally:
        engine.dispose()


def test_answer_states_include_missing_and_conflicting_evidence(db):
    samples = [
        ({"isAnswered": True}, None),
        ({"_official_source": "wb_feedback_api", "answer": None}, None),
        ({"answer": {"answerText": "Есть ответ"}}, None),
        ({"isAnswered": False}, "Устаревший ответ"),
        ({}, "  "),
        ({EVIDENCE_KEY: {"source": "official", "state": "unanswered"}}, "Старый текст"),
        ({}, "Ответ продавца"),
    ]
    for index, (raw, text) in enumerate(samples):
        db.add(ReviewSnapshot(account_id=A, feedback_id=str(index), review_created_at=MIDNIGHT,
                              seller_answer_text=text, raw_json=json.dumps(raw), rating=5))
    db.commit()
    window = Window(MONDAY, MONDAY)
    reported = report_summary(db, A, MONDAY, MONDAY)["reviews"]
    values = overview(db, [A], window)["values"]
    assert reported["saved"] == values["reviews"] == 7
    for field, metric, count in (("answered", "review_answered", 3), ("unanswered", "review_unanswered", 2),
                                 ("answer_unknown", "review_unknown", 2)):
        assert reported[field] == values[metric] == overview_records(db, [A], window, metric, 1, 20)["total"] == count
    assert reported["answer_percent"] == values["answer_pct"] == 42.9
    assert reported["unanswered_percent"] == values["unanswered_pct"] == 28.6
    empty = report_summary(db, A, MONDAY + timedelta(days=1))["reviews"]
    assert empty["answer_percent"] is None and empty["unanswered_percent"] is None


def test_moscow_midnight_and_week_for_publication_later_negative_and_claims(db):
    previous = MIDNIGHT - timedelta(microseconds=1)
    following = MIDNIGHT + timedelta(days=1)
    for i, stamp in enumerate((previous, MIDNIGHT, following, None), 1):
        db.add(ReviewSnapshot(id=i, account_id=A, nm_id="101", feedback_id=str(i), rating=1,
                              review_created_at=stamp))
    # Another review, published last week, turned negative at local midnight.
    db.add(ReviewSnapshot(id=5, account_id=A, nm_id="101", feedback_id="5", rating=4,
                          review_created_at=previous))
    db.add(ReviewRatingAssessment(review_id=5, negative_rating=2, applied_threshold=2,
                                  negative_at=MIDNIGHT, last_rating=4, last_observed_at=following))
    for i, stamp in enumerate(("2026-12-06T21:00:00Z", "2026-12-06T22:00:00", "invalid")):
        db.add(ReturnSnapshot(account_id=A, request_number=str(i), source="internal_archive",
                              raw_json=json.dumps({"nmID": 101, "dt": stamp})))
    db.commit()

    summary = report_summary(db, A, MONDAY, MONDAY)
    values = overview(db, [A], Window(MONDAY, MONDAY))["values"]
    products = product_analytics(db, A, "day", MONDAY, page=1, page_size=20)
    assert summary["reviews"]["saved"] == values["reviews"] == 1
    assert summary["reviews"]["negative"] == products["totals"]["negative_reviews"] == 2
    assert summary["products"][0]["f12_claims"] == values["claims"] == 1
    assert summary["rating_trend"] == [{"week_start": "2026-12-07", "count": 1, "average": 1}]
    assert summary["negative_trend"] == [{"week_start": "2026-12-07", "incoming": 2, "covered_reported": 0}]
    assert report_summary(db, A, date_to=MONDAY)["reviews"]["negative"] == 3
    assert report_summary(db, A, date_from=MONDAY)["reviews"]["negative"] == 3
    all_time = report_summary(db, A)["reviews"]
    assert all_time["saved"] == 5 and all_time["negative"] == 5 and all_time["undated_all"] == 1
    assert business_day(MIDNIGHT.replace(tzinfo=timezone.utc)) == MONDAY
    assert business_day("2026-12-07T02:00:00+06:00") == MONDAY - timedelta(days=1)
