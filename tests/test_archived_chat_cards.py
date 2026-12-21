"""Recover only unambiguous WB purchase cards from synthetic message archives."""

import json

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.chat_cards import backfill_chat_cards, migration_name
from app.config import get_settings
from app.database import Base
from app.models import Account, Chat, LocalDataMigration, Message, OrderSnapshot


@pytest.fixture
def archive(monkeypatch, two_synthetic_accounts):
    settings = get_settings()
    monkeypatch.setattr(settings, "app_mode", "live")
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        with Session(engine, autoflush=False) as db:
            for key in settings.active_account_ids:
                db.add(Account(id=key, name=key, token_env="TEST"))
            db.commit()
            yield (db, *settings.active_account_ids)
    finally:
        engine.dispose()


def add_chat(db, account, key, **fields):
    chat = Chat(account_id=account, wb_chat_id=key, **fields)
    db.add(chat)
    db.flush()
    return chat


def add_card(db, chat, event, rid, *, currency="643", **overrides):
    raw = {
        "chatID": chat.wb_chat_id, "eventID": event, "eventType": "message",
        "isNewChat": True, "replySign": "private-sign", "clientName": "private-name",
        "message": {"text": "private-text", "attachments": {"goodCard": {
            "rid": rid, "nmID": 123, "name": "Лампа", "price": 100,
            "priceCurrency": currency, "unrelated": "private-field",
        }}},
    }
    raw.update(overrides)
    message = Message(account_id=chat.account_id, chat_id=chat.id, sender="buyer",
                      wb_event_id=event, raw_json=json.dumps(raw))
    db.add(message)
    return message


def test_archive_restores_once_per_account_without_copying_private_fields(archive):
    db, first, second = archive
    chat = add_chat(db, first, "shared", unread=4, preview="Последнее сообщение")
    other = add_chat(db, second, "shared")
    demo = add_chat(db, first, "demo", is_demo=True)
    original = add_card(db, chat, "e1", "purchase", currency="")
    raw = original.raw_json
    add_card(db, chat, "e2", "purchase", currency="")
    add_card(db, other, "e1", "purchase")
    add_card(db, demo, "e3", "demo-rid")
    db.commit()

    assert backfill_chat_cards(db, first) == 1
    db.commit()
    assert db.get(LocalDataMigration, migration_name(first)) is not None
    assert db.get(LocalDataMigration, migration_name(second)) is None
    assert original.raw_json == raw
    assert chat.article == "123" and chat.product == "Лампа"
    assert (chat.unread, chat.preview, chat.reply_sign) == (4, "Последнее сообщение", None)
    assert not other.article and not demo.article
    assert json.loads(chat.raw_json)["goodCard"]["rid"] == "purchase"
    order = db.scalars(select(OrderSnapshot)).one()
    assert (order.account_id, order.chat_id, order.nm_id, order.rid) == (first, chat.id, "123", "purchase")
    assert not order.currency and not order.order_date
    for data in (chat.raw_json, order.raw_json):
        assert "private-" not in data and "replySign" not in data and "clientName" not in data
    assert backfill_chat_cards(db, first) == 0
    assert backfill_chat_cards(db, second) == 1
    db.commit()
    assert {(r.account_id, r.chat_id) for r in db.scalars(select(OrderSnapshot))} == {
        (first, chat.id), (second, other.id),
    }


def test_archive_skips_conflicting_orders_and_invalid_event_identity(archive):
    db, account, other = archive
    first = add_chat(db, account, "first")
    add_card(db, first, "a", "one")
    add_card(db, first, "b", "two")
    for key in ("second", "third"):
        add_card(db, add_chat(db, account, key), key, "duplicate")
    add_card(db, add_chat(db, account, "fourth"), "c", "three", chatID="wrong")
    add_card(db, add_chat(db, account, "fifth"), "d", "four", eventID="wrong")
    add_card(db, add_chat(db, account, "sixth"), "e", "five").account_id = other
    db.commit()
    assert backfill_chat_cards(db, account) == 0
    db.commit()
    assert not db.scalar(select(OrderSnapshot.id))
    assert all(not row.article and json.loads(row.raw_json) == {} for row in db.scalars(select(Chat)))


def test_archive_preserves_direct_card_and_existing_order_owner(archive):
    db, account, _ = archive
    raw = json.dumps({"goodCard": {"nmID": 555, "rid": "direct", "price": 250}})
    direct = add_chat(db, account, "direct", raw_json=raw, article="555", product="Кружка")
    old = add_chat(db, account, "old")
    db.add(OrderSnapshot(account_id=account, chat_id=direct.id, nm_id="555", rid="direct"))
    add_card(db, direct, "a", "different")
    add_card(db, old, "b", "direct")
    db.commit()
    assert backfill_chat_cards(db, account) == 0
    db.commit()
    assert (direct.raw_json, direct.article, direct.product) == (raw, "555", "Кружка")
    assert not old.article and json.loads(old.raw_json) == {}
    order = db.scalars(select(OrderSnapshot)).one()
    assert (order.chat_id, order.nm_id, order.rid) == (direct.id, "555", "direct")
