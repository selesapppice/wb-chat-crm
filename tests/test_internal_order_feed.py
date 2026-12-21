import json

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.database import Base
from app.internal_bridge import BridgeError, clear_observations, ingest, pair
from app.models import Account, Chat, InternalWbObservation, OrderFeedSnapshot
from app.workspace_modules import workspace_orders


HOST = "seller-content.wildberries.ru"
PATH = "/ns/orders-api/content-analytics/api/v1/order-feed/orders"


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return Session(engine, expire_on_commit=False)


def _event(account="zhelezoglo", sid="sid-z", *, method="POST", passive=True, source="order_feed_internal"):
    return {
        "account_id": account,
        "supplier_id": sid,
        "source_key": source,
        "passive_observation": passive,
        "request": {
            "host": HOST,
            "path": PATH,
            "method": method,
            "safe_body": {"token": "SECRET", "destination": "PRIVATE REQUEST",
                          "currentPeriod": {"start": "2026-11-29T00:00:00Z", "end": "2026-12-05T23:59:59Z"}},
        },
        "response": {"data": {
            "orders": [{
                "order": {
                    "id": "feed-1", "status": "ordered", "created": "2026-12-01T10:00:00Z",
                    "price": {"seller": 1234}, "destination": "PRIVATE DESTINATION",
                    "stickerID": "PRIVATE STICKER",
                },
                "product": {"name": "Товар", "vendorCode": "SKU-1", "id": 123,
                            "feedbackRating": 4.8, "productRating": 9.5,
                            "photoURL": "https://example.test/PRIVATE PHOTO"},
            }],
            "pageInfo": {"cursor": "PRIVATE CURSOR"},
        }},
    }


def test_order_feed_ingest_is_account_scoped_idempotent_and_private():
    with _session() as session:
        session.add_all([
            Account(id="zhelezoglo", name="Z", token_env="Z"),
            Account(id="darashina", name="D", token_env="D"),
            Chat(account_id="zhelezoglo", wb_chat_id="chat-1", buyer_name="B", article="123"),
        ])
        session.commit()
        pair(session, "zhelezoglo", "sid-z")
        pair(session, "darashina", "sid-d")
        event = _event()
        created, observation_id = ingest(session, event, allowed_hosts={HOST}, max_bytes=200000)
        assert created is True
        row = session.scalar(select(OrderFeedSnapshot))
        assert (row.account_id, row.feed_order_id, row.status_raw) == ("zhelezoglo", "feed-1", "ordered")
        assert (row.product_name, row.vendor_code, row.product_id_raw) == ("Товар", "SKU-1", "123")
        assert row.seller_price_raw == 1234.0
        assert (row.feedback_rating_raw, row.product_rating_raw) == (4.8, 9.5)
        assert row.product_photo_url is None
        observation = session.get(InternalWbObservation, observation_id)
        assert "PRIVATE" not in observation.response_json + observation.request_json
        assert json.loads(observation.request_json)["period_start"] == "2026-11-29"
        assert json.loads(observation.request_json)["period_end"] == "2026-12-05"
        assert workspace_orders(db=session, account_id="zhelezoglo", q="")["captured_periods"] == [{
            "account_id": "zhelezoglo", "start": "2026-11-29", "end": "2026-12-05",
            "has_more_in_response": True, "observed_at": observation.observed_at.isoformat(),
        }]
        assert json.loads(observation.response_json)["order_feed_projection"]["has_more"] is True
        assert ingest(session, event, allowed_hosts={HOST}, max_bytes=200000)[0] is False
        assert session.query(OrderFeedSnapshot).count() == 1
        other = _event(account="darashina", sid="sid-d")
        assert ingest(session, other, allowed_hosts={HOST}, max_bytes=200000)[0] is True
        assert session.query(OrderFeedSnapshot).count() == 2
        assert clear_observations(session) == 2
        assert session.query(OrderFeedSnapshot).count() == 2
        assert session.scalar(select(Chat)).article == "123"


def test_order_feed_post_requires_exact_host_and_passive_observation():
    with _session() as session:
        session.add(Account(id="zhelezoglo", name="Z", token_env="Z"))
        session.commit()
        pair(session, "zhelezoglo", "sid-z")
        for mutation in (
            {"passive_observation": False},
            {"request": {"host": HOST, "path": PATH + "/extra", "method": "POST"}},
            {"request": {"host": "seller.wildberries.ru", "path": PATH, "method": "POST"}},
        ):
            event = _event()
            event.update(mutation)
            with pytest.raises(BridgeError, match="read_only_observation_required"):
                ingest(session, event, allowed_hosts={HOST, "seller.wildberries.ru"}, max_bytes=200000)
        event = _event(source="discovery")
        assert ingest(session, event, allowed_hosts={HOST}, max_bytes=200000)[0] is True
        assert session.query(OrderFeedSnapshot).count() == 0
        assert "PRIVATE" not in session.scalar(select(InternalWbObservation.response_json))
        event = _event(method="GET", passive=False)
        assert ingest(session, event, allowed_hosts={HOST}, max_bytes=200000)[0] is True
        assert session.query(OrderFeedSnapshot).count() == 0
        assert all("PRIVATE" not in row.response_json for row in session.scalars(select(InternalWbObservation)))
