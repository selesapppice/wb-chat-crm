"""Backup/restore checks use only disposable SQLite databases."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from app import local_backup as backup_module, models  # noqa: F401
from app.database import Base, migrate_sqlite_schema
from app.local_backup import (
    BackupError, BackupSpaceError, RuntimeDatabaseLock, backup_if_due, create_backup,
    periodic_backup_loop,
    restore_database, rotate_verified_backups, startup_migration_needed, verify_backup,
)


TEST_SPACE = {"reserve_mib": 0, "margin_mib": 0}


def test_rollback_does_not_revive_old_password_or_used_recovery_codes(tmp_path):
    database = tmp_path / "security.db"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("""CREATE TABLE users (id INTEGER PRIMARY KEY, login TEXT, created_at TEXT,
            role TEXT, active INTEGER, password_salt TEXT, password_hash TEXT)""")
        db.execute("INSERT INTO users VALUES (1,'chief','2026-01-01','manager',1,'old','before')")
        db.execute("INSERT INTO users VALUES (2,'alias','2026-01-01','employee',1,'orig','hash')")
        db.execute("CREATE TABLE user_sessions (user_id INTEGER, revoked_at TEXT)")
        db.execute("INSERT INTO user_sessions VALUES (1,NULL)")
    early = create_backup(database, reason="auto", **TEST_SPACE)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("ALTER TABLE users ADD COLUMN two_factor_json TEXT")
        db.execute("UPDATE users SET password_salt='new', password_hash='after', two_factor_json='2 codes' WHERE id=1")
        db.execute("UPDATE users SET created_at='2026-02-01', two_factor_json='separate identity' WHERE id=2")
    later = create_backup(database, reason="auto", **TEST_SPACE)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE users SET two_factor_json='1 code' WHERE id=1")
    for backup in (later, early):
        restore_database(backup, database, confirm_stopped=True, **TEST_SPACE)
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("SELECT password_salt,password_hash,two_factor_json FROM users WHERE id=1").fetchone() == (
                "new", "after", "1 code")
            assert not db.execute("SELECT 1 FROM user_sessions WHERE revoked_at IS NULL").fetchone()
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT two_factor_json FROM users WHERE id=2").fetchone() == (None,)


def test_rollback_without_current_manager_leaves_original_intact(tmp_path):
    database = tmp_path / "security.db"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("""CREATE TABLE users (id INTEGER PRIMARY KEY, login TEXT, created_at TEXT,
            role TEXT, active INTEGER, password_salt TEXT, password_hash TEXT, two_factor_json TEXT)""")
        db.execute("INSERT INTO users VALUES (1,'chief','2026-01-01','manager',1,'old','before',NULL)")
    snapshot = create_backup(database, reason="auto", **TEST_SPACE)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE users SET active=0")
        db.execute("INSERT INTO users VALUES (2,'next','2026-02-01','manager',1,'new','after',NULL)")
    with pytest.raises(BackupError, match="руководителя"):
        restore_database(snapshot, database, confirm_stopped=True, **TEST_SPACE)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT id FROM users WHERE active=1").fetchall() == [(2,)]


def rows(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as db:
        return [row[0] for row in db.execute("SELECT value FROM important ORDER BY value")]


def test_snapshot_captures_committed_wal_and_skips_recent_auto_backup(tmp_path: Path) -> None:
    database = tmp_path / "crm.db"
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        db.execute("CREATE TABLE important (value TEXT NOT NULL)")
        db.execute("INSERT INTO important VALUES ('report')")
        db.commit()
        db.execute("INSERT INTO important VALUES ('review history')")
        db.commit()
        # The source connection remains open; a raw .db copy would miss WAL.
        snapshot = backup_if_due(database, interval=timedelta(days=1), app_version="test", **TEST_SPACE)
        assert snapshot is not None
        assert rows(snapshot) == ["report", "review history"]
        manifest = verify_backup(snapshot)
        assert manifest["reason"] == "auto"
        assert manifest["table_count"] == 1
        assert not snapshot.with_name(snapshot.name + "-wal").exists()
        assert backup_if_due(database, interval=timedelta(days=1), app_version="test", **TEST_SPACE) is None


def test_rotation_only_removes_our_verified_backups(tmp_path: Path) -> None:
    database = tmp_path / "crm.db"
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE important (value TEXT NOT NULL)")
        db.commit()
    first = create_backup(database, reason="auto", **TEST_SPACE)
    corrupt = create_backup(database, reason="auto", **TEST_SPACE)
    third = create_backup(database, reason="auto", **TEST_SPACE)
    fourth = create_backup(database, reason="auto", **TEST_SPACE)
    manual = create_backup(database, reason="manual", **TEST_SPACE)
    unrelated = tmp_path / "crm_backups" / "other.sqlite3"
    unrelated.write_bytes(b"not ours")
    corrupt.write_bytes(b"broken")

    removed = rotate_verified_backups(database, reason="auto", keep_last=2)

    assert removed == [first]
    assert not first.exists()
    assert corrupt.exists()  # Invalid data is never removed by retention.
    assert third.exists() and fourth.exists() and manual.exists() and unrelated.exists()
    with pytest.raises(BackupError):
        verify_backup(corrupt)


def test_restore_requires_stopped_crm_and_preserves_prior_database(tmp_path: Path) -> None:
    database = tmp_path / "crm.db"
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE important (value TEXT NOT NULL)")
        db.execute("INSERT INTO important VALUES ('original snapshot')")
        db.commit()
    snapshot = create_backup(database, **TEST_SPACE)
    with closing(sqlite3.connect(database)) as db:
        db.execute("DELETE FROM important")
        db.execute("INSERT INTO important VALUES ('new local work')")
        db.commit()

    with pytest.raises(BackupError, match="Stop the CRM"):
        restore_database(snapshot, database, **TEST_SPACE)
    with RuntimeDatabaseLock(database):
        with pytest.raises(BackupError, match="locked"):
            restore_database(snapshot, database, confirm_stopped=True, **TEST_SPACE)
    assert rows(database) == ["new local work"]

    preserved = restore_database(snapshot, database, confirm_stopped=True, **TEST_SPACE)

    assert rows(database) == ["original snapshot"]
    assert preserved is not None
    assert verify_backup(preserved)["reason"] == "before_restore"
    assert rows(preserved) == ["new local work"]
    assert verify_backup(snapshot)["reason"] == "manual"


def test_rejected_corrupt_snapshot_leaves_database_untouched(tmp_path: Path) -> None:
    database = tmp_path / "crm.db"
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE important (value TEXT NOT NULL)")
        db.execute("INSERT INTO important VALUES ('keep me')")
        db.commit()
    snapshot = create_backup(database, **TEST_SPACE)
    snapshot.write_bytes(b"invalid")
    with pytest.raises(BackupError):
        restore_database(snapshot, database, confirm_stopped=True, **TEST_SPACE)
    assert rows(database) == ["keep me"]


def test_periodic_task_creates_one_due_snapshot_without_duplicates(tmp_path: Path) -> None:
    database = tmp_path / "crm.db"
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE important (value TEXT NOT NULL)")
        db.commit()

    async def run_once() -> None:
        task = asyncio.create_task(periodic_backup_loop(
            database, directory=None, interval_hours=24, keep_last=7, app_version="test", **TEST_SPACE,
        ))
        try:
            for _ in range(100):
                if list((tmp_path / "crm_backups").glob("*.sqlite3")):
                    return
                await asyncio.sleep(0.02)
            raise AssertionError("Periodic backup did not create a snapshot")
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run_once())
    asyncio.run(run_once())
    snapshots = list((tmp_path / "crm_backups").glob("*.sqlite3"))
    assert len(snapshots) == 1
    assert verify_backup(snapshots[0])["reason"] == "auto"


def test_low_space_prevents_backup_without_touching_source(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "crm.db"
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE important (value TEXT NOT NULL)")
        db.execute("INSERT INTO important VALUES ('keep')")
        db.commit()
    monkeypatch.setattr(backup_module, "_free_bytes", lambda _path: 100 * 1024 * 1024)
    with pytest.raises(BackupSpaceError, match="Not enough disk space"):
        create_backup(database, reserve_mib=100, margin_mib=1)
    assert rows(database) == ["keep"]
    assert not (tmp_path / "crm_backups").exists()


def test_space_drop_during_snapshot_discards_partial_file(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "crm.db"
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE important (value TEXT NOT NULL)")
        db.commit()
    readings = iter([150 * 1024 * 1024, 50 * 1024 * 1024])
    monkeypatch.setattr(backup_module, "_free_bytes", lambda _path: next(readings))
    with pytest.raises(BackupSpaceError, match="configured free-space reserve"):
        create_backup(database, reserve_mib=100, margin_mib=1)
    assert not list((tmp_path / "crm_backups").iterdir())


def test_restore_budget_includes_destination_and_rollback(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "crm.db"
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE important (value TEXT NOT NULL)")
        db.execute("INSERT INTO important VALUES ('current')")
        db.commit()
    snapshot = create_backup(database, **TEST_SPACE)
    monkeypatch.setattr(backup_module, "_free_bytes", lambda _path: 1 * 1024 * 1024)
    with pytest.raises(BackupSpaceError, match="destination space"):
        restore_database(snapshot, database, confirm_stopped=True, reserve_mib=1, margin_mib=0)
    assert rows(database) == ["current"]
    assert len(list((tmp_path / "crm_backups").glob("*.sqlite3"))) == 1


def test_schema_preflight_skips_unchanged_database(tmp_path: Path) -> None:
    database = tmp_path / "crm.db"
    assert startup_migration_needed(database) is False
    engine = create_engine(f"sqlite:///{database.as_posix()}")
    try:
        Base.metadata.create_all(engine)
        migrate_sqlite_schema(engine)
    finally:
        engine.dispose()
    assert startup_migration_needed(database) is False
    with closing(sqlite3.connect(database)) as db:
        db.execute("DROP TABLE ai_settings")
        db.commit()
    assert startup_migration_needed(database) is True


def test_seller_media_backfill_on_existing_claim_requires_backup(tmp_path):
    from sqlalchemy.orm import Session
    from app.return_f12 import SELLER_PROJECTION_MIGRATION

    path = tmp_path / "existing-claim.db"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        Base.metadata.create_all(engine)
        migrate_sqlite_schema(engine)
        with Session(engine) as db:
            db.add(models.Account(id="case", name="Кабинет", token_env="TEST"))
            db.flush()
            db.add(models.ReturnSnapshot(account_id="case", request_number="existing"))
            db.add(models.LocalDataMigration(name="return_seller_projection_v1"))
            db.commit()
            assert startup_migration_needed(path)
            db.add(models.LocalDataMigration(name=SELLER_PROJECTION_MIGRATION))
            db.commit()
            assert not startup_migration_needed(path)
    finally:
        engine.dispose()


def test_startup_migration_adds_public_audience_to_previous_one_shot_attempts(tmp_path):
    path = tmp_path / "legacy-replies.db"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        Base.metadata.create_all(engine)
        migrate_sqlite_schema(engine)
        with closing(sqlite3.connect(path)) as db:
            db.execute("ALTER TABLE reply_action_logs DROP COLUMN audience")
            db.execute("""INSERT INTO reply_action_logs
                (account_id, kind, source_id, text_sha256, status, created_at, updated_at)
                VALUES ('cabinet', 'question', 'older', 'hash', 'indeterminate', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""")
            db.commit()
        assert startup_migration_needed(path)
        migrate_sqlite_schema(engine)
        migrate_sqlite_schema(engine)
        assert not startup_migration_needed(path)
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT audience, status FROM reply_action_logs").fetchall() == [("public", "indeterminate")]
    finally:
        engine.dispose()
