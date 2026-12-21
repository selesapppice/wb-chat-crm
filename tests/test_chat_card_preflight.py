"""The one-off projection must never touch an existing live archive unprotected."""

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.chat_cards import migration_name
from app.config import get_settings
from app.database import Base, migrate_sqlite_schema
from app.local_backup import startup_migration_needed
from app.models import Account, Chat, LocalDataMigration, Message


@pytest.fixture
def archive(tmp_path, monkeypatch, two_synthetic_accounts):
    settings = get_settings()
    monkeypatch.setattr(settings, "app_mode", "live")
    path = tmp_path / "archived-cards.db"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        Base.metadata.create_all(engine)
        migrate_sqlite_schema(engine)
        with Session(engine) as db:
            for key in settings.active_account_ids:
                db.add(Account(id=key, name=key, token_env="TEST"))
            db.commit()
            yield path, db, settings
    finally:
        engine.dispose()


def add_message(db, key, *, demo=False):
    chat = Chat(account_id=key, wb_chat_id="sample", is_demo=demo)
    db.add(chat)
    db.flush()
    db.add(Message(account_id=key, chat_id=chat.id, sender="buyer", wb_event_id=f"event-{chat.id}"))
    db.commit()
    return chat


def test_existing_messages_require_one_preflight_per_active_account(archive):
    path, db, settings = archive
    first, second = settings.active_account_ids
    assert not startup_migration_needed(path)
    add_message(db, first)
    add_message(db, second)
    assert startup_migration_needed(path)
    # Inspection alone must never mark the archive as processed.
    assert not db.scalars(select(LocalDataMigration.name)).all()
    db.add(LocalDataMigration(name=migration_name(first)))
    db.commit()
    assert startup_migration_needed(path)
    settings.active_accounts = first
    assert not startup_migration_needed(path)
    settings.active_accounts = second
    assert startup_migration_needed(path)
    db.add(LocalDataMigration(name=migration_name(second)))
    db.commit()
    assert not startup_migration_needed(path)


def test_preflight_excludes_demo_inactive_and_mismatched_rows(archive):
    path, db, settings = archive
    first, second = settings.active_account_ids
    settings.active_accounts = first
    chat = add_message(db, first, demo=True)
    other = add_message(db, second)
    db.add(Message(account_id=first, chat_id=other.id, sender="buyer", wb_event_id="wrong-cabinet"))
    db.commit()
    assert not startup_migration_needed(path)
    chat.is_demo = False
    db.get(Account, first).enabled = False  # previous startup used a different active list
    db.commit()
    settings.app_mode = "demo"
    assert not startup_migration_needed(path)
    settings.app_mode = "live"
    assert startup_migration_needed(path)
