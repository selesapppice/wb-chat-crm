"""Read large chat histories from a disposable SQLite database only."""

from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main as main_module
from app.database import Base
from app.models import Account, Chat, Message


def test_all_chat_pages_and_older_messages_are_available_without_overlap(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'pagination.sqlite3'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    timestamp = datetime(2026, 12, 5, 12)
    with sessions.begin() as db:
        db.add_all([
            Account(id="zhelezoglo", name="Железогло", token_env="TEST_ONLY_A"),
            Account(id="darashina", name="Дарашина", token_env="TEST_ONLY_B"),
        ])
        db.flush()
        db.execute(Chat.__table__.insert(), [
            {"account_id": "zhelezoglo", "wb_chat_id": f"z-{i}",
             "buyer_name": "needle" if i == 8000 else f"Покупатель {i}",
             "unread": 1 if i % 100 == 0 else 0,
             "updated_at": timestamp - timedelta(minutes=i // 3)}
            for i in range(9084)
        ])
        db.execute(Chat.__table__.insert(), [
            {"account_id": "darashina", "wb_chat_id": f"d-{i}",
             "updated_at": timestamp + timedelta(minutes=10)}
            for i in range(10)
        ])
        first_chat_id = db.query(Chat.id).filter(Chat.account_id == "zhelezoglo").order_by(Chat.id).first()[0]
        second_chat_id = first_chat_id + 1
        db.execute(Message.__table__.insert(), [
            {"account_id": "zhelezoglo", "chat_id": first_chat_id,
             "wb_event_id": f"m-{i}", "sender": "buyer", "text": str(i),
             "occurred_at": timestamp - timedelta(minutes=(620 - i) // 3)}
            for i in range(620)
        ])
        db.execute(Message.__table__.insert(), [
            {"account_id": "zhelezoglo", "chat_id": second_chat_id,
             "wb_event_id": f"exact-{i}", "sender": "buyer", "text": str(i),
             "occurred_at": timestamp}
            for i in range(250)
        ])

    def test_db():
        with sessions() as db:
            yield db

    main_module.app.dependency_overrides[main_module.get_db] = test_db
    try:
        client = TestClient(main_module.app)
        ids = []
        cursor = None
        pages = 0
        while True:
            params = {"account_id": "zhelezoglo", "limit": 300}
            if cursor:
                params["cursor"] = cursor
            response = client.get("/api/chats", params=params)
            assert response.status_code == 200, response.text
            page = response.json()
            assert page["shown_total"] == 9084
            ids.extend(chat["id"] for chat in page["chats"])
            pages += 1
            if not page["has_more"]:
                assert page["next_cursor"] is None
                break
            cursor = page["next_cursor"]
            assert cursor
        assert pages == 31
        assert len(ids) == len(set(ids)) == 9084
        assert first_chat_id in ids and ids[-1] > ids[299]
        assert client.get("/api/chats", params={"account_id": "darashina", "cursor": cursor}).status_code == 422
        assert client.get("/api/chats", params={"account_id": "zhelezoglo", "read_filter": "unread", "cursor": cursor}).status_code == 422
        assert client.get("/api/chats", params={"account_id": "zhelezoglo", "q": "needle", "cursor": cursor}).status_code == 422
        searched = client.get("/api/chats", params={"account_id": "zhelezoglo", "q": "needle"}).json()
        assert searched["shown_total"] == 1 and len(searched["chats"]) == 1
        unread = client.get("/api/chats", params={"account_id": "zhelezoglo", "read_filter": "unread"}).json()
        assert unread["shown_total"] == 91
        assert all(chat["unread"] > 0 for chat in unread["chats"])

        first = client.get(f"/api/chats/{first_chat_id}", params={"account_id": "zhelezoglo"})
        assert first.status_code == 200, first.text
        detail = first.json()
        assert len(detail["messages"]) == 250
        assert detail["messages_has_more"] is True
        message_ids = [message["id"] for message in detail["messages"]]
        message_cursor = detail["messages_next_cursor"]
        while message_cursor:
            page_response = client.get(
                f"/api/chats/{first_chat_id}/messages",
                params={"account_id": "zhelezoglo", "cursor": message_cursor},
            )
            assert page_response.status_code == 200, page_response.text
            page = page_response.json()
            assert page["account_id"] == "zhelezoglo" and page["chat_id"] == first_chat_id
            message_ids.extend(message["id"] for message in page["messages"])
            message_cursor = page["next_cursor"]
            assert page["has_more"] == bool(message_cursor)
        assert len(message_ids) == len(set(message_ids)) == 620
        exactly_one_page = client.get(f"/api/chats/{second_chat_id}", params={"account_id": "zhelezoglo"}).json()
        assert len(exactly_one_page["messages"]) == 250
        assert exactly_one_page["messages_has_more"] is False
        assert exactly_one_page["messages_next_cursor"] is None
        assert client.get(f"/api/chats/{first_chat_id}", params={"account_id": "darashina"}).status_code == 404
        assert client.get(f"/api/chats/{first_chat_id}/messages", params={"account_id": "darashina", "cursor": detail["messages_next_cursor"]}).status_code == 404
        assert client.get(f"/api/chats/{second_chat_id}/messages", params={"account_id": "zhelezoglo", "cursor": detail["messages_next_cursor"]}).status_code == 422
        assert client.get(f"/api/chats/{first_chat_id}/messages", params={"account_id": "zhelezoglo", "cursor": "bad"}).status_code == 422
    finally:
        main_module.app.dependency_overrides.pop(main_module.get_db, None)
        engine.dispose()
