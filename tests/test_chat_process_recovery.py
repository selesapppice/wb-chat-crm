"""Abrupt process death, without Python rollback/finally, on a synthetic WAL DB."""
import os
from pathlib import Path
import subprocess
import sys

import pytest
from sqlalchemy import create_engine, func, select

from app.database import Base
from read_cabinet_fixture import bind_fixture, fixture_token_for
from app.models import Account, Chat, Message, SyncState, utcnow
from sqlalchemy.orm import Session


WORKER = r'''
import asyncio, os, sys
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app import services
from app.config import Settings
from app.wb_client import EventPage

url, phase, synthetic_token = sys.argv[1:]
config = Settings(_env_file=None, app_mode="live", active_accounts="zhelezoglo",
                  wb_token_zhelezoglo=synthetic_token, database_url=url, backup_enabled=False)

class Source:
    def __init__(self, *args): self.calls = 0
    async def __aenter__(self): return self
    async def __aexit__(self, *args): pass
    async def list_chats(self): raise AssertionError("Unexpected full refresh")
    async def get_events(self, cursor):
        self.calls += 1
        if self.calls == 1:
            assert cursor == ("next" if phase == "replay" else "start")
            return EventPage([{"chatID":"chat", "eventID":"event", "sender":"buyer",
                               "message":"Recovery test"}], "next" if phase != "replay" else "later")
        return EventPage([], "next" if phase != "replay" else "later")

services.WBChatClient = Source
original = services.cache_order_from_chat
def crash_during_write(db, chat):
    original(db, chat)
    db.flush()
    os._exit(73)
if phase == "during": services.cache_order_from_chat = crash_during_write
with Session(create_engine(url), expire_on_commit=False) as db:
    result = asyncio.run(services.sync_account(db, config, "zhelezoglo"))
    assert result["status"] == "connected"
if phase == "after": os._exit(74)
'''


@pytest.mark.parametrize("phase,exit_code,committed", [("during", 73, False), ("after", 74, True)])
def test_process_death_preserves_atomic_cursor_messages_and_unread(tmp_path, phase, exit_code, committed):
    url = f"sqlite:///{tmp_path / 'crash.sqlite3'}"
    engine = create_engine(url)
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA journal_mode=WAL")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        bind_fixture(db, "zhelezoglo")
        db.add(Account(id="zhelezoglo", name="Synthetic", token_env="TEST", sync_cursor="start"))
        db.add(Chat(account_id="zhelezoglo", wb_chat_id="chat"))
        db.add(SyncState(account_id="zhelezoglo", source="chat_snapshot", last_sync_at=utcnow(), status="success"))
        db.commit()
    root = Path(__file__).resolve().parents[1]
    def run(mode):
        return subprocess.run([sys.executable, "-B", "-c", WORKER, url, mode, fixture_token_for("zhelezoglo")], cwd=root,
                              env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                              capture_output=True, text=True, timeout=30)
    try:
        result = run(phase)
        assert result.returncode == exit_code, result.stderr
        with Session(engine) as db:
            assert db.scalar(select(func.count(Message.id))) == int(committed)
            assert db.scalar(select(Chat.unread)) == int(committed)
            assert db.get(Account, "zhelezoglo").sync_cursor == ("next" if committed else "start")
            assert db.connection().exec_driver_sql("PRAGMA integrity_check").scalar() == "ok"
        result = run("replay" if committed else "resume")
        assert result.returncode == 0, result.stderr
        with Session(engine) as db:
            assert db.scalar(select(func.count(Message.id))) == 1
            assert db.scalar(select(Chat.unread)) == 1
            assert db.get(Account, "zhelezoglo").sync_cursor == ("later" if committed else "next")
    finally:
        engine.dispose()
