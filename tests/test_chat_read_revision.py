"""Reproduce an event arriving between opening a chat and its read acknowledgement."""
from datetime import timedelta

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main
from app.chat_read_coverage import reconcile_unread
from app.config import Settings
from app.database import Base
from app.models import Account, Chat, ChatReadCoverageStart, ChatUnreadInterval, Message, PersonalChatRead, User, utcnow
from app.navigation_counts import personal_counts
from app.user_auth import Principal


def test_stale_read_keeps_unseen_messages_and_other_operators_balances(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(main, "settings", Settings(_env_file=None, app_mode="live", database_url="sqlite://"))
    now = utcnow()
    with sessions.begin() as db:
        db.add(Account(id="test", name="Test", token_env="TEST_ONLY"))
        db.add(ChatReadCoverageStart(account_id="test", started_at=now - timedelta(days=1)))
        db.add(Chat(id=1, account_id="test", wb_chat_id="inbox"))
        for uid in (1, 2):
            db.add(User(id=uid, login=f"operator{uid}", display_name=f"Operator {uid}", role="employee",
                        password_salt="-", password_hash="-"))

    def test_db(request: Request):
        request.state.auth_user = Principal(1, "operator1", "Operator 1", "employee")
        with sessions() as db:
            db.info["reader_id"] = 1
            yield db

    def receive(number, age):
        with sessions.begin() as db:
            chat = db.get(Chat, 1)
            message = Message(account_id="test", chat_id=1, wb_event_id=f"event{number}", sender="buyer",
                              text=f"Message {number}", occurred_at=now - timedelta(minutes=age))
            db.add(message)
            reconcile_unread(db, "test", [chat], changed={1}, incoming=[message])
            assert chat.unread == number

    # Only the two chat routes run. No sync loops or external clients are started.
    app = FastAPI()
    app.get("/api/chats/{chat_id}")(main.get_chat)
    app.post("/api/chats/{chat_id}/read")(main.mark_read)
    app.dependency_overrides[main.get_db] = test_db
    with TestClient(app) as client:
        receive(1, 1)
        first = client.get("/api/chats/1").json()
        assert first["unread"] == 1
        receive(2, 2)  # Delayed event, older than the message on screen.
        path = "/api/chats/1/read"
        assert client.post(path, json={"message_revision": first["message_revision"]}).status_code == 409
        assert client.post(path).status_code == 409
        assert client.post(path, json={"message_revision": -1}).status_code == 422
        with sessions.begin() as db:
            chat = db.get(Chat, 1)
            reconcile_unread(db, "test", [chat], changed={1})
            assert chat.unread == 2
            assert db.scalars(select(ChatUnreadInterval)).one().closed_at is None
            assert db.scalar(select(PersonalChatRead)) is None

        fresh = client.get("/api/chats/1").json()
        assert fresh["unread"] == 2
        assert fresh["message_revision"] > first["message_revision"]
        assert fresh["messages"][-1]["id"] == first["messages"][-1]["id"]
        for _ in range(2):
            result = client.post(path, json={"message_revision": fresh["message_revision"]})
            assert result.status_code == 200 and result.json()["unread_count"] == 0
        with sessions() as db:
            chat = db.get(Chat, 1)
            assert chat.unread == 0
            assert db.scalars(select(ChatUnreadInterval)).one().reader_user_id == 1
            db.info["reader_id"] = 2
            assert personal_counts(db, [chat]) == {1: 2}
    engine.dispose()
