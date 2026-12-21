import asyncio
from datetime import date

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.database import Base
from app.models import Account, ItemRatingSnapshot, OfficialOrderFeedSnapshot, SyncState
from app.official_analytics import sync_item_rating, sync_order_feed


class FakeClient:
    def __init__(self):
        self.calls = []

    async def post(self, path, body):
        self.calls.append((path, body))
        if path.endswith("item-rating"):
            return {"items": [{"nmId": 123, "title": "Блендер", "feedbackRating": {"current": 4.2},
                               "feedbackCount": {"current": 42}, "oneStar": {"current": 2},
                               "disqualified": 3, "isShadowed": False}]}
        return {"snapshotTime": "2026-12-04T10:00:00Z", "currency": "BYN", "orders": [{
            "srid": "order.1.0", "nmId": 123, "status": "buyout", "sellerPrice": 1500,
            "createdAt": "2026-12-01T10:00:00+03:00", "updatedAt": "2026-12-04T10:00:00+03:00",
        }]}


def test_official_analytics_are_scoped_and_cached():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([Account(id="zhelezoglo", name="Железогло", token_env="Z", enabled=True),
                    Account(id="darashina", name="Дарашина", token_env="D", enabled=True)])
        db.commit()
        client = FakeClient()
        settings = Settings(_env_file=None)
        assert asyncio.run(sync_item_rating(db, settings, "zhelezoglo", "secret", client=client))["items"] == 1
        assert asyncio.run(sync_order_feed(db, settings, "zhelezoglo", "secret", client=client))["items"] == 1
        assert asyncio.run(sync_item_rating(db, settings, "zhelezoglo", "secret", client=client))["skipped"]
        assert asyncio.run(sync_order_feed(db, settings, "zhelezoglo", "secret", client=client))["skipped"]
        assert len(client.calls) == 2
        assert client.calls[0][1]["limit"] == 1000
        period = client.calls[0][1]["currentPeriod"]
        assert (date.fromisoformat(period["end"]) - date.fromisoformat(period["start"])).days == 364
        assert client.calls[1][1]["pagination"]["limit"] == 1000
        assert db.scalar(select(ItemRatingSnapshot).where(ItemRatingSnapshot.account_id == "darashina")) is None
        order = db.scalar(select(OfficialOrderFeedSnapshot).where(OfficialOrderFeedSnapshot.account_id == "zhelezoglo"))
        assert order.srid == "order.1.0" and order.nm_id == "123" and order.currency == "BYN"
        states = db.scalars(select(SyncState).where(SyncState.account_id == "zhelezoglo")).all()
        assert {row.source for row in states} == {"item_rating_api", "order_feed_api"}
    engine.dispose()
