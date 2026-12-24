import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.case_services import case_card_payload
from app.database import Base
from app.models import Account, Chat, ReviewSnapshot, OrderSnapshot, ProductSnapshot


@pytest.mark.parametrize("with_rid", [{1, 2}, {1}, {2}])
def test_related_fields_only_from_the_same_order_and_correct_media_owner(with_rid):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        chat = Chat(id=1, account_id="one", article="123", wb_chat_id="chat",
                    raw_json='{"goodCard":{"rid":"r","nmID":123,"cancelDate":"2026-05-03","deliveredAt":"0001-01-01"}}')
        db.add_all([Account(id="one",name="One",token_env="TEST"),chat,
                    ProductSnapshot(account_id="one",nm_id="123",price_json='{"nm_id":"99","price":55}'),
                    OrderSnapshot(account_id="one",rid="r",nm_id="123",chat_id=1)])
        for index, key, related in [(1,"childFeedbackId","2"),(2,"parentFeedbackId","1")]:
            raw = {"id":str(index),key:related,"lastOrderCreatedAt":"2026-01-01","orderStatus":"returned",
                   "productDetails":{"productName":"Book","nmId":123,"supplierArticle":"book"},
                   "photoLinks":[{"fullSize":f"https://feedback04.wbbasket.ru/img/{index}.webp"}]}
            db.add(ReviewSnapshot(id=index,account_id="one",feedback_id=str(index),rid="r" if index in with_rid else None,nm_id="123",
                                  rating=index,current_text="ok",raw_json=json.dumps(raw)))
        db.commit()
        data = case_card_payload(db,chat)
        order = data["chat_context"]
        assert data["price"] is None
        assert order["order_date"] is None and order["order_price"] is None
        assert order["review_order"] == {"status":"Возвращён","last_order_date":"2026-01-01"}
        assert order["cancelled_at"] == "2026-05-03" and not order.get("delivered_at")
        assert data["card"]["vendor_code"] == "book" and data["card"]["title"] == "Book"
        media = data["review"]["media_files"]
        versions = data["review"]["version_details"]
        assert versions["first_version"]["rating"] == 1
        assert versions["current_version"]["rating"] == 2
        assert int(data["review"]["feedback_id"]) in with_rid
        assert db.get(ReviewSnapshot, 1).rid == ("r" if 1 in with_rid else None)
        assert db.get(ReviewSnapshot, 2).rid == ("r" if 2 in with_rid else None)
        assert len(media) == 2
        assert "/review/1/" in media[0]["url"] and "/review/2/" in media[1]["url"]
        chat.article="999"
        conflict = case_card_payload(db,chat)
        assert not conflict["chat_context"]["review_order"]
        assert not conflict["chat_context"].get("cancelled_at")
        assert not conflict["review"]["media_files"]
    engine.dispose()
