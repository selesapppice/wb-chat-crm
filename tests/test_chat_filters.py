"""CHAT-02 filters through the public read API on disposable SQLite."""

from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main as main_module
from app.database import Base
from app.models import Account, Chat, ChatNote, ManagerReport


def test_report_note_search_unread_filters_and_cursor_scope(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'chat-filters.sqlite3'}",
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
        z_chats = [Chat(account_id="zhelezoglo", wb_chat_id=f"z-{i}",
                        buyer_name="needle buyer" if i in {0, 1, 3, 5} else f"Покупатель {i}",
                        unread=1 if i in {0, 1, 2, 4} else 0,
                        updated_at=at - timedelta(minutes=i // 3)) for i in range(60)]
        d_chats = [Chat(account_id="darashina", wb_chat_id=f"d-{i}",
                        buyer_name="needle buyer" if i == 0 else f"Другой покупатель {i}",
                        unread=1, updated_at=at + timedelta(minutes=5 - i)) for i in range(3)]
        db.add_all(z_chats + d_chats)
        db.flush()
        db.add_all([
            ChatNote(account_id="zhelezoglo", chat_id=z_chats[i].id, text=f"Заметка {i}")
            for i in (0, 2, 3, 6)
        ] + [
            # Deliberately inconsistent legacy rows must not cross cabinet boundaries.
            ChatNote(account_id="darashina", chat_id=z_chats[4].id, text="Чужая заметка"),
            ChatNote(account_id="darashina", chat_id=d_chats[0].id, text="Своя заметка"),
        ])
        db.add_all([
            ManagerReport(account_id="zhelezoglo", chat_id=z_chats[1].id, status="draft"),
            ManagerReport(account_id="zhelezoglo", chat_id=z_chats[2].id, status="complete"),
            ManagerReport(account_id="darashina", chat_id=z_chats[5].id, status="complete"),
            ManagerReport(account_id="darashina", chat_id=d_chats[1].id, status="draft"),
            ManagerReport(account_id="darashina", chat_id=d_chats[2].id, status="complete"),
        ])
        ids = {"z": [chat.id for chat in z_chats], "d": [chat.id for chat in d_chats]}

    def test_db():
        with sessions() as db:
            yield db

    main_module.app.dependency_overrides[main_module.get_db] = test_db
    try:
        client = TestClient(main_module.app)

        def page(**params):
            response = client.get("/api/chats", params=params)
            assert response.status_code == 200, response.text
            return response.json()

        missing = page(account_id="zhelezoglo", report_filter="missing", limit=50)
        assert missing["shown_total"] == 58  # A draft already counts as a report.
        assert missing["counts"]["all"] == 58
        assert len(missing["chats"]) == 50 and missing["has_more"] is True
        cursor = missing["next_cursor"]
        tail = page(account_id="zhelezoglo", report_filter="missing", limit=50, cursor=cursor)
        assert len(tail["chats"]) == 8 and tail["has_more"] is False
        missing_ids = [chat["id"] for chat in missing["chats"] + tail["chats"]]
        assert len(missing_ids) == len(set(missing_ids)) == 58
        assert ids["z"][0] in missing_ids and ids["z"][5] in missing_ids
        assert ids["z"][1] not in missing_ids and ids["z"][2] not in missing_ids
        assert page(account_id="zhelezoglo", report_filter="draft")["chats"][0]["id"] == ids["z"][1]
        assert page(account_id="zhelezoglo", report_filter="complete")["chats"][0]["id"] == ids["z"][2]

        present = page(account_id="zhelezoglo", note_filter="present")
        absent = page(account_id="zhelezoglo", note_filter="absent")
        assert {chat["id"] for chat in present["chats"]} == {ids["z"][i] for i in (0, 2, 3, 6)}
        assert absent["shown_total"] == 56 and ids["z"][4] in {chat["id"] for chat in absent["chats"]}

        combined = page(account_id="zhelezoglo", read_filter="unread", q="needle", note_filter="present")
        assert [chat["id"] for chat in combined["chats"]] == [ids["z"][0]]
        assert combined["counts"] == {"all": 2, "unread": 1}
        assert combined["shown_total"] == 1
        assert page(account_id="zhelezoglo", read_filter="unread", q="needle",
                    note_filter="present", report_filter="missing")["shown_total"] == 1
        combined_all = page(account_id="all", read_filter="unread", q="needle", note_filter="present")
        assert {chat["id"] for chat in combined_all["chats"]} == {ids["z"][0], ids["d"][0]}
        assert combined_all["counts"] == {"all": 3, "unread": 2}

        assert page(account_id="darashina", report_filter="missing")["chats"][0]["id"] == ids["d"][0]
        assert page(account_id="darashina", report_filter="missing")["shown_total"] == 1
        assert page(account_id="all", report_filter="missing")["shown_total"] == 59
        assert page(account_id="all", note_filter="present")["shown_total"] == 5

        for changed in (
            {"report_filter": "complete"}, {"note_filter": "present"},
            {"read_filter": "unread"}, {"q": "needle"},
            {"account_id": "darashina"}, {"review_filter": "present"},
            {"return_filter": "present"},
        ):
            params = {"account_id": "zhelezoglo", "report_filter": "missing",
                      "limit": 50, "cursor": cursor, **changed}
            assert client.get("/api/chats", params=params).status_code == 422
        assert client.get("/api/chats", params={"account_id": "zhelezoglo",
                                                 "report_filter": "missing", "cursor": "broken"}).status_code == 422
    finally:
        main_module.app.dependency_overrides.pop(main_module.get_db, None)
        engine.dispose()
