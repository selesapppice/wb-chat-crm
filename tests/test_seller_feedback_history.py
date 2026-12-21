"""Daily history keeps Rating 2.0 F/G aggregate changes without double counting."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, SellerFeedbackHistory, SellerFeedbackSnapshot
from app.seller_feedback_repository import backfill_fg_history, upsert_fg_snapshot
from app.workspace_modules import workspace_seller_feedback_trend


def test_fg_history_deduplicates_same_day_and_keeps_latest_change():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    start = datetime(2026, 12, 5, 8, 0, tzinfo=timezone.utc)
    with Session(engine) as db:
        db.add_all([Account(id="zhelezoglo", name="Железогло", token_env="Z"),
                    Account(id="darashina", name="Дарашина", token_env="D")])
        db.flush()
        upsert_fg_snapshot(db, "zhelezoglo", "123", 10, 9, start, 2, True)
        upsert_fg_snapshot(db, "zhelezoglo", "123", 10, 9, start + timedelta(hours=1), 2, True)
        upsert_fg_snapshot(db, "zhelezoglo", "123", 11, 9, start + timedelta(hours=2), 2, True)
        upsert_fg_snapshot(db, "zhelezoglo", "123", 12, 10, start + timedelta(days=1), 2, True)
        upsert_fg_snapshot(db, "darashina", "123", 7, 7, start, 1, True)
        db.commit()
        rows = db.scalars(select(SellerFeedbackHistory).where(
            SellerFeedbackHistory.account_id == "zhelezoglo")).all()
        assert [(row.observed_day, row.total_count, row.counted_count) for row in rows] == [
            ("2026-12-05", 10, 9), ("2026-12-05", 11, 9), ("2026-12-06", 12, 10),
        ]
        trend = workspace_seller_feedback_trend(db=db, account_id="zhelezoglo", nm_id="123")
        assert [(row["date"], row["total_count"], row["counted_count"]) for row in trend["items"]] == [
            ("2026-12-05", 11, 9), ("2026-12-06", 12, 10),
        ]
        assert workspace_seller_feedback_trend(db=db, account_id="darashina", nm_id="123")["items"][0]["total_count"] == 7
        assert workspace_seller_feedback_trend(db=db, account_id="zhelezoglo", nm_id="123", limit=1)["has_more"] is True
        # A later measurement can legitimately return to the morning counts.
        upsert_fg_snapshot(db, "zhelezoglo", "123", 13, 11, start + timedelta(days=1, hours=1), 2, True)
        upsert_fg_snapshot(db, "zhelezoglo", "123", 12, 10, start + timedelta(days=1, hours=2), 3, True)
        db.commit()
        latest = workspace_seller_feedback_trend(db=db, account_id="zhelezoglo", nm_id="123", limit=1)["items"][0]
        assert (latest["total_count"], latest["counted_count"], latest["pages"]) == (12, 10, 3)
    engine.dispose()


def test_fg_history_backfill_from_existing_complete_snapshot_is_idempotent():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id="zhelezoglo", name="Железогло", token_env="Z"))
        db.flush()
        db.add(SellerFeedbackSnapshot(account_id="zhelezoglo", nm_id="123", total_count=20,
                                      counted_count=19, pages=4, complete=True,
                                      observed_at=datetime(2026, 12, 5, 8, 0, tzinfo=timezone.utc)))
        db.commit()
        assert backfill_fg_history(db) == 1
        assert backfill_fg_history(db) == 0
        db.commit()
        assert len(db.scalars(select(SellerFeedbackHistory)).all()) == 1
    engine.dispose()
