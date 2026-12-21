"""The four response groups are disjoint in charts, source records and reports."""

from datetime import date, datetime
import json
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.analytics_overview import Window, overview, overview_records
from app.database import Base
from app.models import Account, ReviewSnapshot
from app.reporting import report_summary
from app.review_answer_evidence import EVIDENCE_KEY


ACCOUNT = "zhelezoglo"
STARS = {
    "_official_source": "wb_feedback_api", "productValuation": 5, "text": "", "pros": "",
    "cons": "", "photoLinks": [], "video": None, "bables": [], "answer": None,
    EVIDENCE_KEY: {"state": "unknown", "source": "official"},
}


def test_rating_only_counts_are_separate_and_reconcile_with_drilldown():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            db.add(Account(id=ACCOUNT, name="Тест", token_env="TEST"))
            db.flush()

            def add(key, day, raw, **fields):
                db.add(ReviewSnapshot(account_id=ACCOUNT, feedback_id=key, rating=5,
                                      review_created_at=datetime(2026, 12, day), raw_json=json.dumps(raw), **fields))

            add("no-fields", 1, {})
            add("other-content", 1, STARS, current_pros="Дополнение")
            add("photo", 1, STARS, media_json='{"photos":["stored"]}')
            add("old-reply", 1, STARS, seller_answer_status="previous")
            add("pending", 2, {**STARS, "id": "pending", "productDetails": {"nmId": 42},
                               "bables": ["Цвет"]}, nm_id=42)
            add("only-stars", 3, STARS)
            add("replied", 4, {"isAnswered": True})
            db.commit()
            window = Window(date(2026, 12, 1), date(2026, 12, 5))
            panel = overview(db, [ACCOUNT], window)
            values = panel["values"]
            report = report_summary(db, ACCOUNT, window.start, window.end)["reviews"]
            assert report["saved"] == values["reviews"] == values["stars_5"] == 7
            assert report["average_rating"] == values["average"] == 5
            from app.workspace_modules import workspace_analytics
            counts = workspace_analytics(db, account_id=ACCOUNT)["counts"]
            assert counts["review_unknown"] == report["answer_unknown"] == 4
            assert counts["review_rating_only"] == report["rating_only"] == 1
            assert report["answer_percent"] == values["answer_pct"] == 14.3
            assert report["unanswered_percent"] == values["unanswered_pct"] == 14.3
            groups = {
                "answered": {"replied"}, "unanswered": {"pending"}, "rating_only": {"only-stars"},
                "unknown": {"no-fields", "other-content", "photo", "old-reply"},
            }
            for group, expected in groups.items():
                metric = "review_" + group
                key = "answer_unknown" if group == "unknown" else group
                details = overview_records(db, [ACCOUNT], window, metric, 1, 20)
                assert values[metric] == report[key] == details["total"] == len(expected)
                assert {r["source_id"] for r in details["items"]} == expected
                if group == "rating_only":
                    item = details["items"][0]
                    assert "Только оценка без ответа" in item["detail"]
                    assert parse_qs(urlsplit(item["href"]).query) == {
                        "section": ["reviews"], "account_id": [ACCOUNT], "feedback_id": ["only-stars"]}

            daily = {p["date"]: p["values"] for p in panel["timeline"]}
            for n, expected in enumerate(((None, None), (0, 100), (0, 0), (100, 0), (None, None)), 1):
                day = date(2026, 12, n)
                v = overview(db, [ACCOUNT], Window(day, day))["values"]
                r = report_summary(db, ACCOUNT, day, day)["reviews"]
                assert (v["answer_pct"], v["unanswered_pct"]) == expected
                assert (r["answer_percent"], r["unanswered_percent"]) == expected
                if n < 5:
                    assert daily[day]["answer_pct"] == v["answer_pct"]
                    assert daily[day]["unanswered_pct"] == v["unanswered_pct"]
    finally:
        engine.dispose()
