"""Offline disaster recovery drills and external-write idempotency."""
import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from starlette.requests import Request

from app import backup_critical, local_backup as backup, main
from app.database import Base, migrate_sqlite_schema
from app.models import Account, Chat, ChatSendReceipt, Message
from app.restore_protection import check_external_send, release_after_reconciliation, restoration_status

SPACE = {"margin_mib": 0, "reserve_mib": 0}


def test_restore_preserves_newer_attempts_and_revokes_sessions(tmp_path):
    path = tmp_path / "crm.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE users(id INTEGER PRIMARY KEY, login TEXT);
            INSERT INTO users VALUES(1, 'test');
            CREATE TABLE user_sessions(id INTEGER PRIMARY KEY, revoked_at TEXT);
            INSERT INTO user_sessions VALUES(1,NULL);
            CREATE TABLE manager_reports(id INTEGER PRIMARY KEY, description TEXT);
            INSERT INTO manager_reports VALUES(1,'sample');
            CREATE TABLE manager_report_operations(id INTEGER PRIMARY KEY, amount INTEGER);
            INSERT INTO manager_report_operations VALUES(1,123);
            CREATE TABLE sales_report_operations(id INTEGER PRIMARY KEY, amount TEXT);
            INSERT INTO sales_report_operations VALUES(1,'120.50'),(2,'15.00');
            CREATE TABLE reply_action_logs(account_id, kind, source_id);
            CREATE TABLE return_action_logs(account_id,request_number,action,status,requested_at);
            CREATE TABLE chat_send_receipts(account_id,wb_chat_id,request_id);
            CREATE TABLE cabinet_write_permissions(account_id,kind,enabled);
            INSERT INTO cabinet_write_permissions VALUES('a','chat',1),('a','review',0);
            INSERT INTO return_action_logs VALUES('a','old','reject1','verified','2026-01-01');
        """)
    old = backup.create_backup(path, **SPACE)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            INSERT INTO reply_action_logs VALUES('a','review','shared'),('a','question','shared');
            INSERT INTO return_action_logs VALUES('a','new','reject1','indeterminate','2026-02-01');
            INSERT INTO chat_send_receipts VALUES('a','chat','lost1');
            UPDATE user_sessions SET revoked_at='2026-02-01';
        """)
    previous = backup.restore_database(old, path, confirm_stopped=True, **SPACE)
    state = restoration_status(path)
    assert previous and state["restore_held"] and state["previous_available"]
    assert state["protected_attempts"] == 4
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM user_sessions WHERE revoked_at IS NULL").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM cabinet_write_permissions WHERE enabled != 0").fetchone()[0] == 0
    engine = create_engine(f"sqlite:///{path}")
    with Session(engine) as db, pytest.raises(HTTPException) as held:
        check_external_send(db, "b", "review", "unrelated")
    assert held.value.status_code == 423
    with pytest.raises(backup.BackupError):
        release_after_reconciliation(path, "old-id", confirm_reconciled=True, confirm_stopped=True)
    release_after_reconciliation(path, state["restore_id"], confirm_reconciled=True, confirm_stopped=True)
    with Session(engine) as db:
        for kind, source, intent in (("review","shared",""), ("question","shared",""),
                                    ("return","new",""), ("chat","chat","lost1")):
            with pytest.raises(HTTPException) as duplicate:
                check_external_send(db, "a", kind, source, intent, state["restore_id"])
            assert duplicate.value.status_code == 409
        for kind in ("review", "question", "return"):
            with pytest.raises(HTTPException):
                check_external_send(db, "b", kind, "shared")
        check_external_send(db, "b", "review", "shared", restore_epoch=state["restore_id"])
        check_external_send(db, "a", "return", "old", restore_epoch=state["restore_id"])
        check_external_send(db, "a", "chat", "chat", "new", state["restore_id"])
        with pytest.raises(HTTPException):
            check_external_send(db, "a", "chat", "chat", "unknown-old", None)
    engine.dispose()
    backup.restore_database(old, path, confirm_stopped=True, **SPACE)
    assert restoration_status(path)["protected_attempts"] == 4
    drill = backup.recovery_drill(old, scratch_parent=tmp_path / "drill", **SPACE)
    assert drill["restore_held"] and not drill["previous_available"]
    assert drill["groups"]["finance"]["rows"] == drill["groups"]["reports"]["rows"] == 1
    assert drill["groups"]["wb_sales"] == {"tables": 1, "rows": 2, "missing": []}
    assert list((tmp_path / "drill").iterdir()) == []


def test_new_destination_holds_without_claiming_knowledge_of_missing_receipts(tmp_path):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE legacy(v)")
    snapshot = backup.create_backup(path, **SPACE)
    new = tmp_path / "new.db"
    assert backup.restore_database(snapshot, new, confirm_stopped=True, **SPACE) is None
    status = restoration_status(new)
    assert status["restore_held"] and status["prior_receipt_tables"] == [] and not status["previous_available"]
    with pytest.raises(backup.BackupError):
        release_after_reconciliation(new, status["restore_id"], confirm_reconciled=False, confirm_stopped=True)


def test_recovery_drill_rejects_active_restored_bridge_session(tmp_path, monkeypatch):
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("CREATE TABLE internal_wb_bridge_sessions (id INTEGER PRIMARY KEY, invalidated_at TEXT)")
        db.execute("INSERT INTO internal_wb_bridge_sessions VALUES (1, NULL)")
    snapshot = backup.create_backup(source, **SPACE)
    assert backup.recovery_drill(snapshot, scratch_parent=tmp_path / "drill", **SPACE)["restore_held"]
    normal_protection = backup.protect_restored_database

    def broken_protection(staged, previous):
        normal_protection(staged, previous)
        with closing(sqlite3.connect(staged)) as db, db:
            db.execute("UPDATE internal_wb_bridge_sessions SET invalidated_at=NULL")

    monkeypatch.setattr(backup, "protect_restored_database", broken_protection)
    with pytest.raises(backup.BackupError, match="active bridge session"):
        backup.recovery_drill(snapshot, scratch_parent=tmp_path / "drill", **SPACE)
    assert list((tmp_path / "drill").iterdir()) == []


@pytest.mark.parametrize(("table", "group"), [
    ("chats", "wb_chats"), ("question_snapshots", "wb_questions"), ("product_snapshots", "wb_products"),
])
def test_recovery_drill_compares_chat_question_and_product_data(tmp_path, monkeypatch, table, group):
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as db, db:
        for name in ("chats", "question_snapshots", "product_snapshots"):
            db.execute(f'CREATE TABLE "{name}" (id INTEGER PRIMARY KEY, value TEXT)')
            db.execute(f'INSERT INTO "{name}" VALUES (1, ?)', ("original",))
    snapshot = backup.create_backup(source, **SPACE)
    normal_protection = backup.protect_restored_database

    def broken_protection(staged, previous):
        normal_protection(staged, previous)
        with closing(sqlite3.connect(staged)) as db, db:
            db.execute(f'UPDATE "{table}" SET value=?', ("changed",))

    with monkeypatch.context() as patch:
        patch.setattr(backup, "protect_restored_database", broken_protection)
        with pytest.raises(backup.BackupError, match=f"Restored content differs in {table}"):
            backup.recovery_drill(snapshot, scratch_parent=tmp_path / "drill", **SPACE)
    result = backup.recovery_drill(snapshot, scratch_parent=tmp_path / "drill", **SPACE)
    assert result["groups"][group] == {"tables": 1, "rows": 1, "missing": []}
    assert list((tmp_path / "drill").iterdir()) == []


def test_failed_final_verification_keeps_new_target_empty(tmp_path, monkeypatch):
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE sample(id INTEGER)")
    snapshot = backup.create_backup(source, **SPACE)
    target = tmp_path / "new.db"
    normal_check = backup._check_integrity
    def fail_final(path):
        if path == target:
            raise backup.BackupError("injected final integrity failure")
        return normal_check(path)
    monkeypatch.setattr(backup, "_check_integrity", fail_final)
    with pytest.raises(backup.BackupError, match="injected"):
        backup.restore_database(snapshot, target, confirm_stopped=True, **SPACE)
    assert not target.exists() and backup.verify_backup(snapshot)


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_failed_replacement_preserves_latest_work_in_verified_snapshot(tmp_path, monkeypatch, rollback_fails):
    path = tmp_path / "crm.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE important(value TEXT)")
        db.execute("INSERT INTO important VALUES ('old')")
    snapshot = backup.create_backup(path, **SPACE)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE important SET value='latest unsent work'")

    normal_check = backup._check_integrity
    failed = False

    def fail_after_publication(candidate):
        nonlocal failed
        if candidate == path and not failed:
            with closing(sqlite3.connect(candidate)) as db:
                replaced = db.execute("SELECT value FROM important").fetchone()[0] == "old"
            if replaced:
                failed = True
                raise backup.BackupError("injected publication failure")
        return normal_check(candidate)

    normal_replace = backup.os.replace

    def fail_rollback(source, target):
        if rollback_fails and str(source).endswith(".rollback-partial"):
            raise OSError("injected rollback failure")
        return normal_replace(source, target)

    monkeypatch.setattr(backup, "_check_integrity", fail_after_publication)
    monkeypatch.setattr(backup.os, "replace", fail_rollback)
    with pytest.raises(backup.BackupError) as error:
        backup.restore_database(snapshot, path, confirm_stopped=True, **SPACE)
    assert failed
    candidates = list(tmp_path.rglob("*.sqlite3"))
    preserved = []
    for candidate in candidates:
        if candidate == path:
            continue
        try:
            manifest = backup.verify_backup(candidate)
        except backup.BackupError:
            continue
        if manifest["reason"] == "before_restore":
            preserved.append(candidate)
    assert len(preserved) == 1
    with closing(sqlite3.connect(preserved[0])) as db:
        assert db.execute("SELECT value FROM important").fetchone()[0] == "latest unsent work"
    if rollback_fails:
        assert "automatic rollback failed" in str(error.value)
        assert str(preserved[0]) in str(error.value)
    else:
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT value FROM important").fetchone()[0] == "latest unsent work"
    assert not list(tmp_path.glob(".*-partial"))


def test_adaptive_committed_critical_changes_and_cheap_status(tmp_path, monkeypatch):
    path = tmp_path / "crm.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    migrate_sqlite_schema(engine)
    with Session(engine) as db:
        db.add(Account(id="a",name="A",token_env="TEST"))
        db.commit()
    kwargs = dict(directory=None, interval=timedelta(days=1), keep_last=2, app_version="test",
                  critical_interval=timedelta(microseconds=1), **SPACE)
    daily, _ = backup._backup_if_due_with_delay(path, **kwargs)
    assert backup.verify_backup(daily)["reason"] == "auto"
    baseline = backup_critical.revision(path)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE accounts SET status='polling'")
    with engine.connect() as conn:
        conn.exec_driver_sql("UPDATE accounts SET enabled=0")
        conn.rollback()
    assert backup_critical.revision(path) == baseline and backup._backup_if_due_with_delay(path, **kwargs)[0] is None
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE accounts SET enabled=0")
    created, _ = backup._backup_if_due_with_delay(path, **kwargs)
    assert backup.verify_backup(created)["reason"] == "critical"
    assert backup._backup_if_due_with_delay(path, **kwargs)[0] is None
    engine.dispose()
    settings = SimpleNamespace(backup_enabled=True, backup_directory="", backup_interval_hours=24)
    monkeypatch.setattr(backup, "_sha256", lambda *_: pytest.fail("status rehashed the database"))
    assert backup.backup_status(path, settings)["status"] == "verified"
    backup._status_path(path).unlink()
    assert backup.backup_status(path, settings)["status"] == "recorded"
    monkeypatch.setattr(backup, "_free_bytes", lambda *_: 0)
    with pytest.raises(backup.BackupSpaceError):
        backup.create_backup(path)
    assert backup.backup_status(path, settings)["status"] == "failed"


def test_backup_status_warns_when_last_backup_exceeds_twice_interval(tmp_path, monkeypatch):
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE sample(id INTEGER)")
    snapshot = backup.create_backup(source, **SPACE)
    created = datetime.fromisoformat(backup.verify_backup(snapshot)["created_at"])
    settings = SimpleNamespace(backup_enabled=True, backup_directory="", backup_interval_hours=24)
    elapsed = timedelta(hours=48)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (created + elapsed).astimezone(tz or timezone.utc)

    monkeypatch.setattr(backup, "datetime", Clock)
    assert backup.backup_status(source, settings)["status"] == "verified"
    elapsed += timedelta(seconds=1)
    assert backup.backup_status(source, settings)["status"] == "stale"
    backup._write_manifest(backup._status_path(source), {
        "last_failure_at": Clock.now(timezone.utc).isoformat(), "reason": "Ошибка создания или проверки",
    })
    assert backup.backup_status(source, settings)["status"] == "failed"
    settings.backup_enabled = False
    assert backup.backup_status(source, settings)["status"] == "disabled"


def test_chat_pending_commit_failure_and_new_identical_intent(tmp_path, monkeypatch):
    from app.config import Settings
    path = tmp_path / "chat.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    calls = []

    class Client:
        def __init__(self, *args): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def refresh_reply_sign(self, wb_id): return "local"
        async def send_message(self, sign, text):
            calls.append(text)
            return {"success":True}

    monkeypatch.setattr(main, "WBChatClient", Client)
    monkeypatch.setattr(main, "settings", Settings(_env_file=None, app_mode="live", allow_send_messages=True,
                                                  wb_token_zhelezoglo="fake"))
    request = Request({"type":"http","headers":[]})
    with Session(engine) as db:
        db.add(Account(id="zhelezoglo",name="Test",token_env="FAKE"))
        db.add(Chat(id=1,account_id="zhelezoglo",wb_chat_id="c",is_demo=False))
        db.commit()
        identity = {"account_id":"zhelezoglo","wb_chat_id":"c"}
        first = main.SendMessageBody(text="Здравствуйте", request_id=uuid4(), **identity)
        with pytest.raises(HTTPException):
            main.chat_send_intent(1, db, "other", "c")
        for mismatch in ({"account_id":"other","wb_chat_id":"c"}, {"account_id":"zhelezoglo","wb_chat_id":"other"}):
            with pytest.raises(HTTPException):
                asyncio.run(main.send_message(1, main.SendMessageBody(text=first.text,request_id=uuid4(),**mismatch), request, db))
        assert not calls
        normal_commit = db.commit
        def fail_final_commit():
            if calls:
                raise RuntimeError("injected final commit failure")
            normal_commit()
        monkeypatch.setattr(db,"commit",fail_final_commit)
        with pytest.raises(RuntimeError, match="injected"):
            asyncio.run(main.send_message(1, first, request, db))
        db.rollback()
    with Session(engine) as db:
        assert db.scalars(select(ChatSendReceipt.status)).one() == "pending"
        with pytest.raises(HTTPException) as duplicate:
            asyncio.run(main.send_message(1, first, request, db))
        assert duplicate.value.status_code == 409 and len(calls) == 1
        assert main.chat_send_intent(1, db, **identity, request_id=first.request_id)["status"] == "pending"
        second = main.SendMessageBody(text=first.text, request_id=uuid4(), **identity)
        sent = asyncio.run(main.send_message(1, second, request, db))
        assert asyncio.run(main.send_message(1, second, request, db)) == sent
        assert len(calls) == 2 and db.scalars(select(Message)).one().text == first.text
        with pytest.raises(HTTPException):
            asyncio.run(main.send_message(1, main.SendMessageBody(text="Другое",request_id=second.request_id,**identity), request, db))
    engine.dispose()
