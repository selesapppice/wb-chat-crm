"""Chat filters must use cabinet-scoped product and RID links."""

import json
from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main as main_module
from app.database import Base
from app.models import (
    Account, Chat, Message, OrderSnapshot, ProductSnapshot, ReturnHistorySnapshot,
    ReturnSnapshot, ReviewSnapshot,
)


def test_product_review_return_filters_use_confirmed_links(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'chat-links.sqlite3'}",
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    at = datetime(2026, 12, 5, 12)
    with sessions.begin() as db:
        db.add_all([
            Account(id="zhelezoglo", name="Железогло", token_env="TEST_ONLY_A"),
            Account(id="darashina", name="Дарашина", token_env="TEST_ONLY_B"),
        ])
        db.flush()
        card_chat = Chat(account_id="zhelezoglo", wb_chat_id="card", article="123",
                         seller_article="V-123", buyer_name="Оксана 100%_", updated_at=at)
        f12_chat = Chat(account_id="zhelezoglo", wb_chat_id="f12", article="456",
                        updated_at=at)
        same_article_chat = Chat(account_id="zhelezoglo", wb_chat_id="other", article="456",
                                 buyer_name="Оксана 100Xx",
                                 updated_at=at)
        other_account_chat = Chat(account_id="darashina", wb_chat_id="dasha", article="123",
                                  updated_at=at)
        db.add_all([card_chat, f12_chat, same_article_chat, other_account_chat])
        db.flush()
        db.add(Message(account_id="zhelezoglo", chat_id=f12_chat.id,
                       wb_event_id="m-f12", sender="buyer", text="ЛАМПА готова", occurred_at=at))
        db.add(ProductSnapshot(account_id="zhelezoglo", nm_id="123",
                               card_json=json.dumps({"subject": "Блендеры"})))
        db.add_all([
            OrderSnapshot(account_id="zhelezoglo", chat_id=f12_chat.id, rid="RID-Z"),
            OrderSnapshot(account_id="darashina", chat_id=other_account_chat.id, rid="RID-D"),
        ])
        db.add_all([
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="F-Z", rid="RID-Z",
                           rating=2, status_code="excluded", raw_json=json.dumps({
                               "_f12_observation": {
                                   "source": "seller_internal_fetch",
                                   "productInfo": {"category": "Лампы"},
                               },
                           })),
            ReviewSnapshot(account_id="darashina", feedback_id="F-D", rid="RID-D",
                           rating=2, status_code="visible"),
        ])
        db.add(ReturnSnapshot(account_id="zhelezoglo", request_number="R-Z",
                              rid="RID-Z", raw_json='{"status": 2, "statusEx": 10}'))
        db.add(ReturnHistorySnapshot(account_id="darashina", sale_id="S-D", rid="RID-D"))
        ids = {"card": card_chat.id, "f12": f12_chat.id,
               "unlinked": same_article_chat.id, "other": other_account_chat.id}

    def test_db():
        with sessions() as db:
            yield db

    main_module.app.dependency_overrides[main_module.get_db] = test_db
    try:
        client = TestClient(main_module.app)

        def ids_for(**params):
            response = client.get("/api/chats", params={"account_id": "all", **params})
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["shown_total"] == data["counts"]["all"]
            return {item["id"] for item in data["chats"]}

        assert ids_for(article="V-123") == {ids["card"]}
        assert ids_for(q="оксана") == {ids["card"], ids["unlinked"]}
        assert ids_for(q="100%_") == {ids["card"]}
        assert ids_for(q="лампа") == {ids["f12"]}
        assert ids_for(category="Блендеры") == {ids["card"]}
        assert ids_for(category="Лампы") == {ids["f12"]}
        assert ids_for(review_filter="present") == {ids["f12"], ids["other"]}
        assert ids_for(review_filter="present", review_rating=2,
                       review_status="excluded") == {ids["f12"]}
        assert ids_for(review_filter="absent") == {ids["card"], ids["unlinked"]}
        assert ids_for(return_filter="present") == {ids["f12"], ids["other"]}
        assert ids_for(return_filter="present", return_status="statusEx:10") == {ids["f12"]}
        assert ids_for(return_filter="absent") == {ids["card"], ids["unlinked"]}
        assert ids_for(date_from="2026-12-06") == set()
        assert ids_for(date_to="2026-12-04") == set()
    finally:
        main_module.app.dependency_overrides.pop(main_module.get_db, None)
        engine.dispose()


def test_chat_activity_dates_follow_moscow_calendar(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'chat-dates.sqlite3'}",
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with sessions.begin() as db:
        db.add(Account(id="zhelezoglo", name="Железогло", token_env="TEST_ONLY_A"))
        db.flush()
        for label, hour, minute, day in (
            ("before", 20, 59, 4), ("start", 21, 0, 4),
            ("end", 20, 59, 5), ("after", 21, 0, 5),
        ):
            db.add(Chat(account_id="zhelezoglo", wb_chat_id=label,
                        updated_at=datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)))

    def test_db():
        with sessions() as db:
            yield db

    main_module.app.dependency_overrides[main_module.get_db] = test_db
    try:
        response = TestClient(main_module.app).get("/api/chats", params={
            "account_id": "zhelezoglo", "date_from": "2026-12-05", "date_to": "2026-12-05",
        })
        assert response.status_code == 200, response.text
        assert {chat["wb_chat_id"] for chat in response.json()["chats"]} == {"start", "end"}
        assert response.json()["shown_total"] == 2
    finally:
        main_module.app.dependency_overrides.pop(main_module.get_db, None)
        engine.dispose()
