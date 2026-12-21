from datetime import datetime

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app import main as main_module
from app.database import Base, ensure_message_search
from app.models import Account, Chat, Message


def test_fts_prefilter_gives_same_results_as_plain_scan(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'fts.sqlite3'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    now = datetime(2026, 12, 5, 12)
    with sessions.begin() as db:
        db.add(Account(id="a", name="A", token_env="TEST_ONLY"))
        db.add(Account(id="b", name="B", token_env="TEST_ONLY"))
        db.flush()
        db.execute(Chat.__table__.insert(), [
            {"account_id": "a", "wb_chat_id": f"c{i}", "buyer_name": "x", "updated_at": now} for i in range(3)])
        ids = [row[0] for row in db.execute(text("SELECT id FROM chats ORDER BY id"))]
        db.execute(Message.__table__.insert(), [
            {"account_id": "a", "chat_id": ids[0], "wb_event_id": "1", "sender": "buyer",
             "text": "Здравствуйте, где мой ЗАКАЗ?", "occurred_at": now},
            {"account_id": "a", "chat_id": ids[1], "wb_event_id": "2", "sender": "buyer",
             "text": "Заказ пришёл с браком (50%)", "occurred_at": now},
            {"account_id": "a", "chat_id": ids[2], "wb_event_id": "3", "sender": "buyer",
             "text": "ничего", "occurred_at": now},
            # A message of another cabinet must not make chat 3 match.
            {"account_id": "b", "chat_id": ids[2], "wb_event_id": "4", "sender": "buyer",
             "text": "чужой заказ", "occurred_at": now},
        ])
    assert ensure_message_search(engine) is True
    assert ensure_message_search(engine) is True  # идемпотентно

    def test_db():
        with sessions() as db:
            yield db

    main_module.app.dependency_overrides[main_module.get_db] = test_db
    try:
        client = TestClient(main_module.app)

        def found(query):
            data = client.get("/api/chats", params={"account_id": "a", "q": query}).json()
            return sorted(chat["id"] for chat in data["chats"])

        assert found("заказ") == ids[:2]
        assert found("где мой") == [ids[0]]
        assert found("(50%)") == [ids[1]]
        assert found("зак") == ids[:2]
        assert found("за") == ids[:2]  # короче трёх символов — прежний путь

        with sessions.begin() as db:
            db.execute(text("UPDATE messages SET text='новое слово' WHERE wb_event_id='3'"))
            db.execute(text("DELETE FROM messages WHERE wb_event_id='1'"))
        assert found("слово") == [ids[2]]
        assert found("где мой") == []
    finally:
        main_module.app.dependency_overrides.clear()
