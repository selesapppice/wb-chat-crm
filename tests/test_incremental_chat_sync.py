"""Offline sync checks with a single synthetic cabinet and temporary SQLite."""
import asyncio
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, delete, event, func, insert, select
from sqlalchemy.orm import sessionmaker

from app import services
from app.config import Settings
from app.database import Base
from read_cabinet_fixture import bind_fixture, fixture_token_for
from app.models import Account, Chat, Message, OrderSnapshot, SyncLog, SyncState, utcnow
from app.chat_sync_metrics import chat_sync_metrics
from app.repositories import AccountRepository
from app.wb_client import EventPage


ACCOUNT = "zhelezoglo"


def card(wid, price):
    return {"chatID": wid, "goodCard": {"rid": "rid-" + wid, "price": price, "nmID": 123},
            "addTimestamp": 1700000000000}


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'pilot.sqlite3'}"
    config = Settings(_env_file=None, app_mode="live", active_accounts=ACCOUNT,
                      wb_token_zhelezoglo=fixture_token_for(ACCOUNT), database_url=url, backup_enabled=False)
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    with sessions.begin() as db:
        bind_fixture(db, ACCOUNT)
        db.add(Account(id=ACCOUNT, name="Пилот", token_env="TEST", sync_cursor="start"))
        db.add_all([Chat(account_id=ACCOUNT, wb_chat_id=wid, raw_json=json.dumps(card(wid, 100)))
                    for wid in ("a", "b")])
        db.add(SyncState(account_id=ACCOUNT, source="chat_snapshot", last_sync_at=utcnow(), status="success"))

    state = SimpleNamespace(snapshot=[], snapshots=0, cursors=[], pages=[], orders=[], loaded=[], db=sessions)

    class Source:
        def __init__(self, *args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def list_chats(self):
            state.snapshots += 1
            return state.snapshot

        async def get_events(self, cursor):
            state.cursors.append(cursor)
            page = state.pages.pop(0)
            if isinstance(page, Exception):
                raise page
            return page

    cache = services.cache_order_from_chat

    def record_order(db, chat):
        state.orders.append(chat.wb_chat_id)
        return cache(db, chat)

    def sync(*pages, expected="connected"):
        state.pages = list(pages)
        state.loaded.clear()
        state.orders.clear()
        with sessions() as db:
            event.listen(db, "loaded_as_persistent",
                         lambda _, obj: state.loaded.append(obj.wb_chat_id) if isinstance(obj, Chat) else None)
            result = asyncio.run(services.sync_account(db, config, ACCOUNT))
        assert result["status"] == expected and not state.pages
        return result

    state.sync = sync
    monkeypatch.setattr(services, "WBChatClient", Source)
    monkeypatch.setattr(services, "cache_order_from_chat", record_order)
    try:
        yield state
    finally:
        engine.dispose()


def test_opening_card_is_cached_in_incremental_cycle_and_retained_on_sparse_list(pilot):
    event = {"chatID": "new", "eventID": "opening", "isNewChat": True, "eventType": "message",
             "message": {"attachments": {"goodCard": {"rid": "order-1", "nmID": 321,
                          "name": "Лампа", "price": 100, "priceCurrency": ""}}}}
    pilot.sync(EventPage([event], "p1"), EventPage([], "p2"))
    with pilot.db.begin() as db:
        assert db.scalar(select(OrderSnapshot)).currency is None
        db.scalar(select(SyncState).where(SyncState.source == "chat_snapshot")).last_sync_at = utcnow() - timedelta(days=1)
    pilot.snapshot = [{"chatID": "new"}]
    pilot.sync(EventPage([event], "p3"), EventPage([], "p4"))
    with pilot.db() as db:
        chat = db.scalar(select(Chat).where(Chat.wb_chat_id == "new"))
        assert chat.product == "Лампа" and chat.article == "321"
        assert json.loads(chat.raw_json)["goodCard"]["rid"] == "order-1"
        assert db.scalar(select(func.count(OrderSnapshot.id)).where(OrderSnapshot.chat_id == chat.id)) == 1


def test_idle_and_incremental_pages_do_not_replay_chat_archive(pilot):
    with pilot.db.begin() as db:
        db.execute(insert(Chat), [{"account_id": ACCOUNT, "wb_chat_id": f"archived-{i}"}
                                  for i in range(9082)])
    idle = pilot.sync(EventPage([], "ready"))
    assert idle["repository_mode"] == "incremental" and idle["events"] == 0
    assert not pilot.loaded and not pilot.orders
    one = {"chat": {"chatID": "a"}, "eventID": "e1", "sender": "buyer", "message": {"text": "Первое"}}
    two = {"chatID": "new", "eventID": "e2", "sender": "buyer", "message": "Второе"}
    result = pilot.sync(EventPage([one], "p2"), EventPage([one, two], "p3"), EventPage([], "p4"))
    assert result["events"] == result["changed"] == 2
    assert pilot.loaded == ["a"] and sorted(pilot.orders) == ["a", "new"]
    assert pilot.cursors == ["start", "ready", "p2", "p3"] and pilot.snapshots == 0
    with pilot.db.begin() as db:
        assert db.scalar(select(OrderSnapshot.rid)) == "rid-a"
        db.execute(delete(OrderSnapshot))
    replay = pilot.sync(EventPage([one, two], "p4"), expected="partial")
    assert replay["events"] == replay["changed"] == 0
    assert pilot.cursors[-1] == "p4"
    with pilot.db() as db:
        assert db.scalar(select(func.count(Chat.id))) == 9085
        assert db.scalar(select(func.count(Message.id))) == 2
        assert db.scalar(select(OrderSnapshot.rid)) == "rid-a"
        assert sorted(db.execute(select(Chat.wb_chat_id, Chat.unread).where(Chat.unread > 0))) == [
            ("a", 1), ("new", 1)]


def test_full_snapshot_repairs_old_orders_even_for_chats_absent_from_wb(pilot):
    with pilot.db.begin() as db:
        db.scalar(select(SyncState)).last_sync_at = utcnow() - timedelta(days=1)
    pilot.snapshot = [card("a", 225), card("new", 350)]
    result = pilot.sync(EventPage([], "complete"))
    assert result["repository_mode"] == "snapshot" and result["chats"] == 2
    assert sorted(pilot.orders) == ["a", "b", "new"]
    with pilot.db() as db:
        assert dict(db.execute(select(OrderSnapshot.rid, OrderSnapshot.order_price)).all()) == {
            "rid-a": 225, "rid-b": 100, "rid-new": 350}
    pilot.sync(EventPage([], None))
    assert pilot.snapshots == 1 and not pilot.loaded and not pilot.orders


def test_incremental_failure_rolls_back_messages_and_cursor(pilot, monkeypatch):
    page = EventPage([{"chatID": "a", "eventID": "e", "sender": "buyer", "text": "Тест"}], "next")

    def fail(*args):
        raise RuntimeError("local order write failed")

    with monkeypatch.context() as patch:
        patch.setattr(services, "cache_order_from_chat", fail)
        with pytest.raises(RuntimeError, match="local order write failed"):
            pilot.sync(page, EventPage([], None))
    with pilot.db() as db:
        assert db.get(Account, ACCOUNT).sync_cursor == "start"
        assert db.scalar(select(func.count(Message.id))) == 0
    assert pilot.sync(page, EventPage([], None))["events"] == 1
    with pilot.db() as db:
        assert db.get(Account, ACCOUNT).sync_cursor == "next"
        assert db.scalar(select(func.count(Message.id))) == 1


def test_history_batches_commit_complete_wb_pages_and_resume(pilot):
    events = [{"chatID": "a", "eventID": f"evt-{i}", "sender": "buyer", "message": str(i)}
              for i in range(3000)]
    first = pilot.sync(EventPage(events, "3000"), expected="partial")
    assert first["events"] == 3000 and first["more_events"]
    second = pilot.sync(EventPage(events[-1:], "3001"), EventPage([], "3001"))
    assert second["events"] == 0 and not second["more_events"]
    assert pilot.cursors[-2:] == ["3000", "3001"]
    with pilot.db() as db:
        assert db.scalar(select(func.count(Message.id))) == 3000
        assert db.get(Account, ACCOUNT).sync_cursor == "3001"


def test_large_history_resumes_from_committed_page_before_claiming_success(pilot):
    def page(n):
        return EventPage([{"chatID": "a", "eventID": f"evt-{n}", "sender": "buyer", "message": str(n)}], str(n))

    first = pilot.sync(*(page(n) for n in range(1, 21)), expected="partial")
    assert first["events"] == 20 and "20 страниц" in first["warning"]
    with pilot.db() as db:
        assert db.get(Account, ACCOUNT).sync_cursor == "20"
        assert db.scalar(select(SyncLog.error)) == "page_limit"
        assert chat_sync_metrics(db, ACCOUNT, utcnow())["success_count"] == 0
    # Reopen through a new session and fail in the middle of the second batch.
    second = pilot.sync(page(21), RuntimeError("interrupted"), expected="partial")
    assert second["events"] == 1 and pilot.cursors[-2:] == ["20", "21"]
    with pilot.db() as db:
        assert db.get(Account, ACCOUNT).sync_cursor == "21"
        assert chat_sync_metrics(db, ACCOUNT, utcnow())["success_count"] == 0
    repeated = EventPage(page(21).events + page(22).events, "22")
    assert pilot.sync(repeated, EventPage([], "22"))["events"] == 1
    assert pilot.cursors[-2:] == ["21", "22"]
    with pilot.db() as db:
        assert db.scalar(select(func.count(Message.id))) == 22
        assert db.scalar(select(Chat.unread).where(Chat.wb_chat_id == "a")) == 22
        assert db.get(Account, ACCOUNT).sync_cursor == "22"
        assert chat_sync_metrics(db, ACCOUNT, utcnow())["success_count"] == 1


@pytest.mark.parametrize("back", ["100", "99", None])
def test_stalled_page_never_rewinds_or_counts_as_complete(pilot, back):
    pilot.sync(EventPage([], "100"))
    event_item = {"chatID": "a", "eventID": "new", "sender": "buyer", "message": "Привет"}
    page = EventPage([event_item], back)
    for n in (1, 0):
        assert pilot.sync(page, expected="partial")["events"] == n
        with pilot.db() as db:
            assert db.get(Account, ACCOUNT).sync_cursor == "100"
            assert db.scalar(select(SyncLog.error).order_by(SyncLog.id.desc())) == "page_position"
            assert chat_sync_metrics(db, ACCOUNT, utcnow())["success_count"] == 1
    pilot.sync(EventPage([], "99"), expected="partial")
    pilot.sync(EventPage([event_item], "101"), EventPage([], "101"))
    assert pilot.cursors[-2:] == ["100", "101"]
    with pilot.db() as db:
        assert db.scalar(select(func.count(Message.id))) == 1
        assert db.get(Account, ACCOUNT).sync_cursor == "101"


def test_large_event_batch_uses_bounded_lookup(pilot):
    with pilot.db.begin() as db:
        ids = {f"row{i}" for i in range(1201)}
        db.execute(insert(Chat), [{"account_id": ACCOUNT, "wb_chat_id": wid} for wid in ids])
        statements = []
        event.listen(db.connection(), "before_cursor_execute",
                     lambda conn, cursor, stmt, params, *args: statements.append(len(params)))
        repo = AccountRepository(db, ACCOUNT)
        assert repo.chats_by_wb_id(set()) == {} and not statements
        assert set(repo.chats_by_wb_id(ids)) == ids
        assert statements == [501, 501, 202]


def test_first_page_timeout_is_not_a_successful_poll(pilot):
    pilot.sync(EventPage([], "100"))
    with pilot.db() as db:
        previous = db.get(Account, ACCOUNT).last_sync_at
    assert previous is not None
    with pytest.raises(TimeoutError):
        pilot.sync(TimeoutError("fixture"))
    with pilot.db() as db:
        account = db.get(Account, ACCOUNT)
        assert account.status == "error"
        assert account.last_sync_at == previous
        assert account.sync_cursor == "100"
        assert db.scalar(select(SyncLog.status).order_by(SyncLog.id.desc())) == "error"
