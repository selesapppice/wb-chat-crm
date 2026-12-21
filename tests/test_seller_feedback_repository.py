from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from app.database import Base, migrate_sqlite_schema
from app.models import Account, SellerFeedbackHistory, SellerFeedbackSnapshot
from app.seller_feedback_repository import read_counted_stars, upsert_fg_snapshot
from app.workspace_modules import workspace_analytics


def test_fg_snapshot_is_cabinet_scoped_and_partial_cannot_replace_complete():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    migrate_sqlite_schema(engine)
    migrate_sqlite_schema(engine)
    assert "seller_feedback_snapshots" in inspect(engine).get_table_names()
    now = datetime.now(timezone.utc)
    with Session(engine) as db:
        db.add_all([
            Account(id="zhelezoglo", name="Железогло", token_env="Z"),
            Account(id="darashina", name="Дарашина", token_env="D"),
        ])
        db.flush()
        first = upsert_fg_snapshot(db, "zhelezoglo", "123", 20, 19, now, 3, True)
        upsert_fg_snapshot(db, "zhelezoglo", "123", 2, 1, now + timedelta(minutes=1), 1, False)
        second = upsert_fg_snapshot(db, "darashina", "123", 7, 6, now, 2, True)
        assert first.total_count == 20 and first.counted_count == 19
        assert second.total_count == 7
        db.commit()
        rows = db.scalars(select(SellerFeedbackSnapshot)).all()
        assert len(rows) == 2
        result = workspace_analytics(db=db, account_id="zhelezoglo")
        assert result["seller_feedback_full_by_product"] == [{
            "account_id": "zhelezoglo", "nm_id": "123", "total_count": 20,
            "counted_count": 19, "pages": 3, "complete": True,
            "source": "seller_internal_fetch", "observed_at": now.replace(tzinfo=None).isoformat(),
        }]
        assert workspace_analytics(db=db, account_id="darashina")["seller_feedback_full_by_product"][0]["total_count"] == 7
    engine.dispose()


def test_fg_snapshot_rejects_bad_counts_and_source():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        now = datetime.now(timezone.utc)
        with pytest.raises(ValueError):
            upsert_fg_snapshot(db, "zhelezoglo", "123", 1, 2, now, 1, True)
        with pytest.raises(ValueError):
            upsert_fg_snapshot(db, "zhelezoglo", "123", 1, 1, now, 1, True, source="manual")
    engine.dispose()


def test_full_stars_follow_the_observation_and_do_not_leak_into_older_days():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    when = datetime(2026, 12, 4, 21, tzinfo=timezone.utc)
    with Session(engine) as db:
        db.add(Account(id="zhelezoglo", name="Железогло", token_env="Z"))
        db.flush()
        def save(at, stars=None, complete=True):
            return upsert_fg_snapshot(db, "zhelezoglo", "81", 3, 2, at, 2, complete, counted_stars=stars)

        assert read_counted_stars(save(when)) is None
        assert read_counted_stars(save(when, [0, 0, 0, 1, 1])) == [0, 0, 0, 1, 1]
        assert read_counted_stars(save(when)) == [0, 0, 0, 1, 1]
        with pytest.raises(ValueError, match="conflicting_observation"):
            save(when, [2, 0, 0, 0, 0])
        assert read_counted_stars(save(when + timedelta(hours=1), complete=False)) == [0, 0, 0, 1, 1]
        save(when + timedelta(hours=2), [2, 0, 0, 0, 0])
        save(when - timedelta(seconds=1))
        db.commit()
        history = db.scalars(select(SellerFeedbackHistory).order_by(SellerFeedbackHistory.observed_day)).all()
        assert [(row.observed_day, read_counted_stars(row)) for row in history] == [
            ("2026-12-04", None), ("2026-12-05", [2, 0, 0, 0, 0])]
        for invalid in ([True, 1, 0, 0, 0], [1, 1], [1, -1, 0, 0, 2], [0, 0, 0, 0, 0]):
            with pytest.raises(ValueError, match="histogram_invalid"):
                save(when, invalid)
        assert read_counted_stars(save(when + timedelta(days=1))) is None
    engine.dispose()
