"""Offline replay of chat media in a single synthetic cabinet."""
import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import services
from app.config import Settings
from app.customer_media import fill_missing_media, message_attachments
from app.database import Base
from read_cabinet_fixture import bind_fixture, fixture_token_for
from app.models import Account, Chat, ChatReadCoverageStart, Message, SyncState, utcnow
from app.wb_client import EventPage


ACCOUNT = "zhelezoglo"
PHOTO = "https://chat-basket-02.wbbasket.ru/example/1.jpg"
FILE = "57d41707-bc04-41eb-992e-5e038bd4cd44"


def event(*images, **values):
    return {"chatID": "a", "eventID": "same", "sender": "buyer",
            "addTimestamp": 1700000000000,
            "message": {"text": "Фото", "attachments": {"images": list(images)}}, **values}


@pytest.fixture
def pilot(monkeypatch):
    config = Settings(_env_file=None, app_mode="live", active_accounts=ACCOUNT, backup_enabled=False,
                      database_url="sqlite://", wb_token_zhelezoglo=fixture_token_for(ACCOUNT))
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    with sessions.begin() as db:
        bind_fixture(db, ACCOUNT)
        db.add(Account(id=ACCOUNT, name="Пилот", token_env="TEST", sync_cursor="begin"))
        db.add(ChatReadCoverageStart(account_id=ACCOUNT, started_at=datetime(2023,1,1,tzinfo=timezone.utc)))
        db.add_all(Chat(account_id=ACCOUNT, wb_chat_id=key) for key in ("a", "b"))
        db.add(SyncState(account_id=ACCOUNT, source="chat_snapshot", last_sync_at=utcnow(), status="success"))
    state = SimpleNamespace(db=sessions, pages=[], cursors=[])

    class Client:
        def __init__(self, *args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get_events(self, cursor):
            state.cursors.append(cursor)
            return state.pages.pop(0)

    def sync(*pages, expected="connected"):
        state.pages = list(pages)
        with sessions() as db:
            result = asyncio.run(services.sync_account(db, config, ACCOUNT))
        assert result["status"] == expected and not state.pages
        return result

    monkeypatch.setattr(services, "WBChatClient", Client)
    state.sync = sync
    try:
        yield state
    finally:
        engine.dispose()


def test_later_page_recovers_photo_without_second_message_or_receipt(pilot, monkeypatch):
    first = event({"url": ""})
    later = event({"url": PHOTO, "downloadID": FILE, "extra": "ignored"})
    result = pilot.sync(EventPage([first], "second"), EventPage([later], "end"), EventPage([], "ready"))
    assert pilot.cursors == ["begin", "second", "end"]
    assert result["events"] == result["changed"] == 1
    with pilot.db() as db:
        row = db.scalars(select(Message)).one()
        assert json.loads(row.raw_json) == event({"url": PHOTO, "downloadID": FILE})
        assert row.chat.unread == 1 and row.text == "Фото"
        link = message_attachments(row)[0].view(row, "chat")["url"]
        assert link and FILE not in link
    monkeypatch.setattr(services, "open_report_follow_ups", lambda *_: pytest.fail("Duplicate report trigger"))
    again = pilot.sync(EventPage([later, event({"url": PHOTO + "2"})], "ready"), expected="partial")
    assert again["events"] == again["changed"] == 0
    with pilot.db() as db:
        row = db.scalars(select(Message)).one()
        assert row.chat.unread == 1 and message_attachments(row)[0].view(row, "chat")["url"] == link


def test_saved_event_only_matches_same_chat_sender_and_explicit_identity(pilot):
    pilot.sync(EventPage([event({"url": ""})], None), expected="partial")
    wrong = [event({"url": PHOTO}, **kw) for kw in (
        {"chatID": "b"}, {"chat": {"chatID": "b"}}, {"sender": "seller"},
        {"sender": None}, {"eventType": "system"}, {"eventId": "different"},
        {"eventID": None, "id": "same"}, {"senderType": "seller"},
    )]
    assert pilot.sync(EventPage(wrong, None), expected="partial")["changed"] == 0
    with pilot.db() as db:
        row = db.scalars(select(Message)).one()
        original = (row.id, row.occurred_at, row.chat.updated_at, row.chat.unread, row.chat.preview)
        assert message_attachments(row)[0].original is None
    result = pilot.sync(EventPage([event({"url": PHOTO})], "done"), EventPage([], "after"))
    assert result["events"] == 0 and result["changed"] == 1
    with pilot.db() as db:
        row = db.scalars(select(Message)).one()
        assert message_attachments(row)[0].original == PHOTO
        assert original == (row.id, row.occurred_at, row.chat.updated_at, row.chat.unread, row.chat.preview)
        assert db.get(Account, ACCOUNT).sync_cursor == "after"


def test_only_matching_unique_id_can_repair_a_gallery():
    saved = event({"id": "a"}, {"id": "b"}, {"id": "c", "url": PHOTO})
    incoming = event({"id": "c", "url": PHOTO + "2"}, {"id": "b", "downloadID": FILE}, {"id": "x", "url": PHOTO})
    assert fill_missing_media(saved, [incoming])
    assert saved == event({"id": "a"}, {"id": "b", "downloadID": FILE}, {"id": "c", "url": PHOTO})


@pytest.mark.parametrize("old,new", [
    (event({}, {}), event({"url": PHOTO}, {"url": PHOTO + "2"})),
    (event({}), event({"url": PHOTO}, {"url": PHOTO + "2"})),
    (event({"id": "a"}), event({"id": "b", "url": PHOTO})),
    (event({"id": "a"}), event({"id": "a", "url": PHOTO}, {"id": "a", "downloadID": FILE})),
    (event({"name": "one"}), event({"name": "two", "url": PHOTO})),
    (event({}), event({"downloadID": "invalid", "url": "https://example.org/image.jpg"})),
    (event({}), event({"url": PHOTO + "?secret=ignored"})),
    (event({}), event({"url": PHOTO}, files=[{"name": "extra"}])),
])
def test_ambiguous_or_unsafe_replays_are_ignored(old, new):
    original = json.dumps(old)
    assert not fill_missing_media(old, [new])
    assert json.dumps(old) == original


def test_mixed_containers_do_not_hide_verified_links_or_treat_text_as_media():
    file = {"url": PHOTO, "contentType": "image/jpeg"}
    data = event({"url": ""}, files=[file], attachments={"images": [file]})
    row = SimpleNamespace(raw_json=json.dumps(data), attachment_url=None)
    files = message_attachments(row)
    assert [f.original for f in files] == [None, PHOTO]
    row.raw_json = json.dumps({"message": json.dumps(data["message"] | {"files": [file]})})
    assert message_attachments(row) == []


def test_mixed_replay_repairs_missing_sources_without_marking_chat_unread(pilot, monkeypatch):
    video = "https://chat-basket-02.wbbasket.ru/example/1.mp4"
    saved = event({"id": 1, "downloadID": "bad", "url": "https://invalid.example/broken"})
    saved["message"]["attachments"].update(
        videos=[{"id": 2}, {"id": 3, "url": video}],
        files=[{"id": 4, "name": "manual.pdf", "contentType": "application/pdf"}],
    )
    incoming = event({"id": 1, "url": PHOTO})
    incoming["message"]["attachments"].update(
        videos=[{"id": 3, "url": video + "2"}, {"id": 2, "url": video + "3"}],
        files=[{"id": 4, "name": "manual.pdf", "downloadID": FILE, "extra": "ignored"}],
    )
    pilot.sync(EventPage([saved], "next"), EventPage([], "end"))
    with pilot.db.begin() as db:
        row = db.scalars(select(Message)).one()
        row.chat.unread = 0
        identity = (row.id, row.occurred_at, row.chat.updated_at, row.chat.preview)
    monkeypatch.setattr(services, "open_report_follow_ups", lambda *_: pytest.fail("Report reopened"))
    result = pilot.sync(EventPage([incoming], "later"), EventPage([], "done"))
    assert result["changed"] == 1 and result["events"] == 0
    with pilot.db() as db:
        row = db.scalars(select(Message)).one()
        assert row.chat.unread == 0
        assert identity == (row.id, row.occurred_at, row.chat.updated_at, row.chat.preview)
        from app.main import chat_payload
        from app.chat_cards import retain_opening_card
        assert chat_payload(row.chat)["media_revision"] == 1
        restored = retain_opening_card(row.chat, {"goodCard": {"nmID": 10}, "_crm_media_revision": 99})
        assert restored["_crm_media_revision"] == 1
        files = message_attachments(row)
        assert [x.original for x in files] == [PHOTO, video + "3", video, None]
        assert files[-1].download_id == FILE and files[-1].name == "manual.pdf"
        assert "ignored" not in row.raw_json
    assert pilot.sync(EventPage([incoming], "last"), EventPage([], "finish"))["changed"] == 0


@pytest.mark.parametrize("field,kind", [("videos", "video"), ("files", "file")])
def test_replay_without_photos_can_supply_a_single_omitted_attachment(pilot, field, kind):
    saved = event()
    saved["message"].pop("attachments")
    incoming = event()
    incoming["message"]["attachments"] = {field: [{"downloadID": FILE, "extra": "not-for-cache"}]}
    wrong_time = dict(incoming, addTimestamp=1700000001000)
    wrong_sender = dict(incoming, source="seller")
    pilot.sync(EventPage([saved, wrong_time, wrong_sender], "more"), EventPage([], "end"))
    with pilot.db() as db:
        assert not message_attachments(db.scalars(select(Message)).one())
    result = pilot.sync(EventPage([incoming, incoming], "again"), EventPage([], "finished"))
    assert result["events"] == 0 and result["changed"] == 1
    with pilot.db() as db:
        row = db.scalars(select(Message)).one()
        attachment, = message_attachments(row)
        assert attachment.kind == kind and attachment.download_id == FILE
        assert "not-for-cache" not in row.raw_json and row.chat.unread == 1


def test_conflicting_replays_and_cross_type_ids_are_not_guessed(pilot):
    empty = event({"id": "known"})
    one = event({"id": "known", "url": PHOTO})
    two = event({"id": "known", "url": PHOTO + "different"})
    pilot.sync(EventPage([empty, one], "second"), EventPage([two], "third"), EventPage([], "last"))
    with pilot.db() as db:
        assert json.loads(db.scalars(select(Message)).one().raw_json) == empty
    different_kind = event(files=[{"id": "known", "downloadID": FILE}])
    assert not fill_missing_media(empty, [different_kind])
    assert not fill_missing_media(empty, [event({"id": "known", "contentType": "video/mp4", "url": PHOTO})])
    assert not fill_missing_media(event(), [one, two], allow_absent=True)
    assert not fill_missing_media(event(), [event({"url": PHOTO}, {"downloadID": FILE})], allow_absent=True)
    assert not fill_missing_media(event(), [one])
