"""Verified SQLite snapshots and offline restore for the local CRM.

This module intentionally has no dependency on the running SQLAlchemy engine.
Only SQLite's backup API copies a live database, including committed WAL data.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import secrets
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url
from . import backup_critical
from .restore_protection import protect_restored_database, release_after_reconciliation, restoration_status


logger = logging.getLogger(__name__)
FORMAT = "wb-chat-crm-sqlite-backup-v1"
REASONS = {"auto", "critical", "manual", "before_migration", "before_restore"}


class BackupError(RuntimeError):
    """A snapshot cannot be trusted or a restore cannot be performed safely."""


class BackupSpaceError(BackupError):
    """There is not enough disk space to preserve the configured reserve."""


def sqlite_database_path(database_url: str) -> Path | None:
    """Resolve the same filesystem database that SQLAlchemy uses, if any."""
    url = make_url(database_url)
    if not url.drivername.startswith("sqlite") or not url.database or url.database == ":memory:":
        return None
    if url.database.startswith("file:"):
        raise BackupError("SQLite URI database paths are not supported for automatic backups")
    return Path(url.database).expanduser().resolve()


def backup_directory(database: Path, configured: str | Path | None = None) -> Path:
    return Path(configured).expanduser().resolve() if configured else database.parent / "crm_backups"


def _existing_parent(path: Path) -> Path:
    parent = path
    while not parent.exists():
        if parent == parent.parent:
            raise BackupError(f"No existing parent directory for {path}")
        parent = parent.parent
    return parent


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(_existing_parent(path)).free


def _estimated_snapshot_bytes(database: Path) -> int:
    if not database.is_file():
        raise BackupError(f"Source SQLite database is missing: {database}")
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
            page_size = int(db.execute("PRAGMA page_size").fetchone()[0])
            page_count = int(db.execute("PRAGMA page_count").fetchone()[0])
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"Cannot estimate SQLite snapshot size: {exc}") from exc
    return max(database.stat().st_size, page_size * page_count)


def require_backup_space(database: str | Path, *, directory: str | Path | None = None,
                         reserve_mib: int = 1024, margin_mib: int = 32) -> dict[str, int]:
    """Read-only preflight; reserve remains free after one estimated snapshot."""
    if reserve_mib < 0 or margin_mib < 0:
        raise ValueError("Backup space thresholds cannot be negative")
    database = Path(database).resolve()
    folder = backup_directory(database, directory)
    estimate = _estimated_snapshot_bytes(database)
    free = _free_bytes(folder)
    reserve = reserve_mib * 1024 * 1024
    required = estimate + reserve + margin_mib * 1024 * 1024
    if free < required:
        raise BackupSpaceError(
            f"Not enough disk space for a safe SQLite backup: free {free // 1048576} MiB, "
            f"need at least {required // 1048576} MiB "
            f"(snapshot ~{estimate // 1048576} MiB, reserve {reserve_mib} MiB, margin {margin_mib} MiB)"
        )
    return {"free_bytes": free, "estimated_bytes": estimate, "required_bytes": required,
            "reserve_bytes": reserve}


def require_restore_space(snapshot: str | Path, database: str | Path, *,
                          directory: str | Path | None = None,
                          reserve_mib: int = 1024, margin_mib: int = 32) -> dict[str, int]:
    """Budget destination staging plus an atomic rollback stage if needed."""
    if reserve_mib < 0 or margin_mib < 0:
        raise ValueError("Restore space thresholds cannot be negative")
    snapshot = Path(snapshot).resolve()
    database = Path(database).resolve()
    folder = backup_directory(database, directory)
    prior_bytes = _estimated_snapshot_bytes(database) if database.exists() else 0
    stage_bytes = snapshot.stat().st_size
    # Before-restore copy also needs room if the backup folder is on this disk.
    same_volume = os.stat(_existing_parent(folder)).st_dev == os.stat(database.parent).st_dev
    extra_copy = prior_bytes if same_volume and prior_bytes else 0
    free = _free_bytes(database.parent)
    reserve = reserve_mib * 1024 * 1024
    required = reserve + margin_mib * 1024 * 1024 + stage_bytes + prior_bytes + extra_copy
    if free < required:
        raise BackupSpaceError(
            f"Not enough destination space for safe restore: free {free // 1048576} MiB, "
            f"need at least {required // 1048576} MiB including rollback room "
            f"and a {reserve_mib} MiB reserve"
        )
    return {"free_bytes": free, "required_bytes": required, "reserve_bytes": reserve}


def startup_migration_needed(database: str | Path) -> bool:
    """Read-only preflight for schema changes and the startup data backfills.

    New startup migrations must be added to this preflight in the same change.
    If inspection fails, startup fails closed rather than migrating unprotected.
    """
    database = Path(database).resolve()
    if not database.exists() or database.stat().st_size == 0:
        return False
    from . import models, question_repository, review_ai_import  # noqa: F401 - register every mapped table
    from .chat_cards import migration_name
    from .config import get_settings
    from .database import Base, chat_card_migration_accounts
    from .chat_delta import TABLE_DEFINITIONS, trigger_definitions
    from .return_f12 import SELLER_PROJECTION_MIGRATION
    from .return_links import LOOKUP_INDEXES

    def has_row(db: sqlite3.Connection, query: str) -> bool:
        return db.execute(query).fetchone() is not None

    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if set(Base.metadata.tables) - tables:
                return True
            triggers = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
            tracked_triggers = dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'"))
            tracked_tables = dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type='table'"))
            if any(tracked_tables.get(name) != sql for name, sql in TABLE_DEFINITIONS.items()) or any(
                tracked_triggers.get(name) != sql for name, sql in trigger_definitions().items()
            ):
                return True
            if backup_critical.REVISION_TABLE not in tables or backup_critical.trigger_names(tables) - triggers:
                return True
            for name, table in Base.metadata.tables.items():
                columns = {row[1] for row in db.execute(f'PRAGMA table_info("{name}")')}
                if set(table.columns.keys()) - columns:
                    return True
            for name, required in LOOKUP_INDEXES.items():
                installed = {row[1] for row in db.execute(f'PRAGMA index_list("{name}")')}
                if required.keys() - installed:
                    return True
            if has_row(db, "SELECT 1 FROM return_snapshots LIMIT 1") and not db.execute(
                "SELECT 1 FROM local_data_migrations WHERE name = ?", (SELLER_PROJECTION_MIGRATION,)
            ).fetchone():
                return True
            # Match create_schema's scope. The previous accounts.enabled flags
            # are reconciled with configuration only after startup migrations.
            settings = get_settings()
            if not settings.demo_mode:
                for account_id in chat_card_migration_accounts(settings.active_account_ids, db.execute):
                    if db.execute("SELECT 1 FROM local_data_migrations WHERE name = ?",
                                  (migration_name(account_id),)).fetchone():
                        continue
                    if db.execute("""SELECT 1 FROM messages AS m
                                     JOIN chats AS c ON c.id = m.chat_id AND c.account_id = m.account_id
                                     WHERE m.account_id = ? AND c.is_demo = 0 LIMIT 1""",
                                  (account_id,)).fetchone():
                        return True
            report_indexes = {row[1] for row in db.execute('PRAGMA index_list("manager_reports")')}
            if "uq_manager_report_account_chat" not in report_indexes:
                if has_row(db, """SELECT 1 FROM manager_reports GROUP BY account_id, chat_id
                                  HAVING COUNT(*) > 1 LIMIT 1"""):
                    raise BackupError("Duplicate manager reports prevent the required unique index")
                return True
            if has_row(db, """SELECT 1 FROM review_snapshots
                              WHERE (status = 'Виден' AND (status_raw IS NULL OR status_raw = '')
                                     AND COALESCE(status_explicit, 0) = 0)
                                 OR first_seen_at IS NULL OR last_seen_at IS NULL LIMIT 1"""):
                return True
            if has_row(db, """SELECT 1 FROM review_versions
                              WHERE status = 'Виден' AND (status_raw IS NULL OR status_raw = '') LIMIT 1"""):
                return True
            if has_row(db, """SELECT 1 FROM chats
                              WHERE review_status = 'Виден' AND NOT EXISTS (
                                SELECT 1 FROM order_snapshots AS orders
                                JOIN review_snapshots AS reviews
                                  ON reviews.account_id = chats.account_id AND reviews.rid = orders.rid
                                WHERE orders.chat_id = chats.id AND reviews.status_explicit = 1
                                  AND reviews.status_code = 'visible') LIMIT 1"""):
                return True
            if has_row(db, """SELECT 1 FROM manager_reports AS reports
                              WHERE NOT EXISTS (SELECT 1 FROM manager_report_revisions AS revisions
                                                WHERE revisions.report_id = reports.id
                                                  AND revisions.event_key = 'legacy-baseline') LIMIT 1"""):
                return True
            if has_row(db, """SELECT 1 FROM manager_reports AS reports
                              WHERE reports.status = 'complete'
                                AND reports.return_channel IN ('in_lk', 'outside_lk')
                                AND reports.amount_kopecks IS NOT NULL
                                AND NOT EXISTS (SELECT 1 FROM manager_report_operations AS operations
                                                WHERE operations.report_id = reports.id
                                                  AND operations.client_key = 'legacy-report:' || reports.id)
                              LIMIT 1"""):
                return True
            if has_row(db, """SELECT 1 FROM seller_feedback_snapshots AS snapshots
                              WHERE snapshots.complete = 1 AND snapshots.observed_at IS NOT NULL AND NOT EXISTS (
                                SELECT 1 FROM seller_feedback_history AS history
                                WHERE history.account_id = snapshots.account_id
                                  AND history.nm_id = snapshots.nm_id
                                  AND history.total_count = snapshots.total_count
                                  AND history.counted_count = snapshots.counted_count
                                  AND history.observed_day = date(snapshots.observed_at, '+3 hours')
                                  AND (history.observed_at > snapshots.observed_at
                                       OR (history.observed_at = snapshots.observed_at
                                           AND (snapshots.counted_stars_json IS NULL
                                                OR history.counted_stars_json IS NOT NULL))))
                              LIMIT 1"""):
                return True
            return False
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"Cannot inspect database before migration: {exc}") from exc


def _fingerprint(database: Path) -> str:
    value = os.path.normcase(str(database.resolve())).encode("utf-8")
    return hashlib.sha256(value).hexdigest()[:16]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_file(path: Path) -> None:
    # Windows requires a writable file handle for FlushFileBuffers/os.fsync.
    with path.open("r+b") as stream:
        os.fsync(stream.fileno())


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _check_integrity(path: Path) -> dict[str, int]:
    if not path.is_file() or path.is_symlink():
        raise BackupError(f"SQLite file is missing or unsafe: {path}")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
            checks = [row[0] for row in db.execute("PRAGMA integrity_check")]
            if checks != ["ok"]:
                raise BackupError(f"SQLite integrity check failed: {path.name}")
            tables = db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
            user_version = db.execute("PRAGMA user_version").fetchone()[0]
            return {"table_count": int(tables), "user_version": int(user_version)}
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"Cannot read SQLite file {path.name}: {exc}") from exc


def _snapshot(source: Path, target: Path) -> dict[str, int]:
    if target.exists():
        raise FileExistsError(target)
    if not source.is_file() or source.is_symlink():
        raise BackupError(f"Source SQLite database is missing or unsafe: {source}")
    try:
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as source_db:
            with closing(sqlite3.connect(target, timeout=15)) as target_db:
                source_db.backup(target_db, pages=128, sleep=0.1)
                # The deliverable is one standalone database, never a WAL pair.
                mode = target_db.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
                if mode.lower() != "delete":
                    raise BackupError("Snapshot could not switch to standalone journal mode")
        info = _check_integrity(target)
        _fsync_file(target)
        return info
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"SQLite backup failed: {exc}") from exc


def _manifest_path(snapshot: Path) -> Path:
    return snapshot.with_name(snapshot.name + ".json")


def _write_manifest(path: Path, data: dict[str, Any]) -> None:
    partial = path.with_name(f".{path.name}.{secrets.token_hex(8)}.partial")
    try:
        with partial.open("x", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(partial, path)
        _fsync_directory(path.parent)
    finally:
        partial.unlink(missing_ok=True)


def verify_backup(snapshot: str | Path) -> dict[str, Any]:
    """Require both our manifest/checksum and SQLite's full integrity check."""
    snapshot = Path(snapshot)
    if snapshot.is_symlink():
        raise BackupError("Backup path is a symlink")
    snapshot = snapshot.resolve()
    manifest_path = _manifest_path(snapshot)
    if not snapshot.is_file() or snapshot.is_symlink() or not manifest_path.is_file() or manifest_path.is_symlink():
        raise BackupError("Backup file or its verification manifest is missing")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BackupError("Backup manifest is unreadable") from exc
    if not isinstance(data, dict) or data.get("format") != FORMAT or data.get("filename") != snapshot.name:
        raise BackupError("This is not a CRM backup with a matching manifest")
    if data.get("size_bytes") != snapshot.stat().st_size or data.get("sha256") != _sha256(snapshot):
        raise BackupError("Backup checksum or size does not match the manifest")
    info = _check_integrity(snapshot)
    if info != {"table_count": data.get("table_count"), "user_version": data.get("user_version")}:
        raise BackupError("Backup schema information does not match the manifest")
    return data


def _candidate_backups(directory: Path, database: Path, reason: str) -> list[tuple[Path, dict[str, Any]]]:
    prefix = f"wbcrm-{_fingerprint(database)}-"
    verified: list[tuple[Path, dict[str, Any]]] = []
    if not directory.is_dir():
        return verified
    for candidate in directory.glob(f"{prefix}*-{reason}-*.sqlite3"):
        if candidate.is_symlink() or candidate.parent.resolve() != directory.resolve():
            continue
        try:
            data = verify_backup(candidate)
            if data.get("source_fingerprint") == _fingerprint(database) and data.get("reason") == reason:
                created = datetime.fromisoformat(data["created_at"])
                if created.tzinfo is None or created > datetime.now(timezone.utc) + timedelta(minutes=5):
                    raise BackupError("Backup timestamp is invalid")
                verified.append((candidate, data))
        except (BackupError, KeyError, TypeError, ValueError) as exc:
            logger.warning("Skipping unverified local backup %s: %s", candidate.name, exc)
    verified.sort(key=lambda item: (item[1]["created_at"], item[0].name), reverse=True)
    return verified


def rotate_verified_backups(database: str | Path, *, directory: str | Path | None = None,
                            reason: str = "auto", keep_last: int = 7) -> list[Path]:
    """Delete only our verified snapshots beyond the selected retention count."""
    if reason not in REASONS or keep_last < 1:
        raise ValueError("Invalid backup rotation settings")
    database = Path(database).resolve()
    folder = backup_directory(database, directory)
    removed: list[Path] = []
    for snapshot, _ in _candidate_backups(folder, database, reason)[keep_last:]:
        # A fresh check immediately before deleting protects against changes
        # since enumeration and never treats unrelated files as ours.
        verify_backup(snapshot)
        snapshot.unlink()
        _manifest_path(snapshot).unlink()
        removed.append(snapshot)
    return removed


def _recorded_backups(database: Path, folder: Path):
    fingerprint = _fingerprint(database)
    entries = []
    for path in folder.glob(f"wbcrm-{fingerprint}-*.sqlite3.json"):
        try:
            if path.is_symlink() or path.stat().st_size > 32768:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            snapshot = path.with_suffix("")
            if (data["format"] != FORMAT or data["filename"] != snapshot.name
                    or data["source_fingerprint"] != fingerprint or data["reason"] not in REASONS
                    or snapshot.is_symlink() or snapshot.stat().st_size != data["size_bytes"]):
                continue
            stamp = datetime.fromisoformat(data["created_at"])
            if stamp.tzinfo and stamp <= datetime.now(timezone.utc) + timedelta(minutes=5):
                entries.append((stamp, data))
        except (OSError, KeyError, ValueError, TypeError):
            continue
    return sorted(entries, key=lambda entry: entry[0], reverse=True)


def _status_path(database):
    return database.with_name(database.name + ".backup-status.json")


def _last_event(database):
    try:
        path = _status_path(database)
        if not path.is_symlink() and path.stat().st_size <= 4096:
            record = json.loads(path.read_text(encoding="utf-8"))
            return record if isinstance(record, dict) else {}
    except (OSError, ValueError):
        pass
    return {}


def backup_status(database, settings):
    database = Path(database).resolve()
    event = _last_event(database)
    try:
        recorded = _recorded_backups(database, backup_directory(database, settings.backup_directory))
    except OSError:
        recorded = []
    success = recorded[0][1].get("created_at") if recorded else None
    failed = event.get("last_failure_at")
    result = {"last_success_at": success, "last_failure_at": failed, "reason": None,
              "status": "unknown", "label": "Нет сведений о резервной копии"}
    if not settings.backup_enabled or getattr(settings, "demo_mode", False):
        result.update(status="disabled", label="Автоматическое копирование выключено")
    elif failed and (not success or failed >= success):
        result.update(status="failed", label="Последняя попытка копирования не удалась", reason=event.get("reason"))
    elif success and datetime.now(timezone.utc) - recorded[0][0] > timedelta(hours=2 * max(settings.backup_interval_hours, 1)):
        result.update(status="stale", label="Резервная копия устарела")
    elif success:
        current = event.get("last_success_at") == success
        result.update(status="verified" if current else "recorded",
                      label="Проверена при создании" if current else "Найдена запись о создании проверенной копии")
    try:
        guard = restoration_status(database) if database.is_file() else {"restore_held": False, "restore_id": None}
    except (sqlite3.Error, ValueError, OSError):
        guard = {"restore_held": True, "restore_id": None}
    return {**result, **guard}


def create_backup(database: str | Path, *, directory: str | Path | None = None,
                  reason: str = "manual", app_version: str = "unknown",
                  keep_last: int | None = None, reserve_mib: int = 1024,
                  margin_mib: int = 32) -> Path:
    if reason == "manual" and keep_last is None:
        keep_last = 3
    source = Path(database).resolve()
    event = _last_event(source)
    try:
        result = _create_backup(database, directory=directory, reason=reason, app_version=app_version,
                                keep_last=keep_last, reserve_mib=reserve_mib, margin_mib=margin_mib)
    except (BackupError, OSError, sqlite3.Error) as exc:
        event.update(last_failure_at=datetime.now(timezone.utc).isoformat(),
                     reason="Недостаточно места" if isinstance(exc, BackupSpaceError) else "Ошибка создания или проверки")
        raise
    else:
        event["last_success_at"] = json.loads(_manifest_path(result).read_text(encoding="utf-8"))["created_at"]
        return result
    finally:
        try:
            if source.is_file():
                _write_manifest(_status_path(source), event)
        except OSError:
            logger.warning("Cannot record backup status")


def _create_backup(database: str | Path, *, directory: str | Path | None = None,
                  reason: str = "manual", app_version: str = "unknown",
                  keep_last: int | None = None, reserve_mib: int = 1024,
                  margin_mib: int = 32) -> Path:
    """Create and verify an atomic snapshot of a running SQLite database."""
    if reason not in REASONS:
        raise ValueError("Unsupported backup reason")
    database = Path(database).expanduser()
    if database.is_symlink():
        raise BackupError("Source database path is a symlink")
    database = database.resolve()
    folder = backup_directory(database, directory)
    budget = require_backup_space(database, directory=folder, reserve_mib=reserve_mib,
                                  margin_mib=margin_mib)
    folder.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(8)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    snapshot = folder / f"wbcrm-{_fingerprint(database)}-{stamp}-{reason}-{token}.sqlite3"
    partial = folder / f".{snapshot.name}.partial"
    published = False
    try:
        info = _snapshot(database, partial)
        if _free_bytes(folder) < budget["reserve_bytes"]:
            raise BackupSpaceError("SQLite snapshot would leave less than the configured free-space reserve")
        digest = _sha256(partial)
        size = partial.stat().st_size
        if snapshot.exists():
            raise FileExistsError(snapshot)
        os.replace(partial, snapshot)
        published = True
        _fsync_directory(folder)
        data = {
            "format": FORMAT, "filename": snapshot.name, "created_at": datetime.now(timezone.utc).isoformat(),
            "reason": reason, "app_version": app_version, "source_name": database.name,
            "source_fingerprint": _fingerprint(database), "size_bytes": size, "sha256": digest,
            "critical_revision": backup_critical.revision(snapshot), **info,
        }
        _write_manifest(_manifest_path(snapshot), data)
        verify_backup(snapshot)
    except Exception:
        partial.unlink(missing_ok=True)
        if published:
            snapshot.unlink(missing_ok=True)
            _manifest_path(snapshot).unlink(missing_ok=True)
        raise
    if keep_last is not None:
        try:
            rotate_verified_backups(database, directory=folder, reason=reason, keep_last=keep_last)
        except Exception:
            logger.exception("Snapshot %s is valid, but rotation failed", snapshot.name)
    return snapshot


def backup_if_due(database: str | Path, *, directory: str | Path | None = None,
                  interval: timedelta = timedelta(days=1), keep_last: int = 7,
                  app_version: str = "unknown", reserve_mib: int = 1024,
                  margin_mib: int = 32) -> Path | None:
    created, _ = _backup_if_due_with_delay(
        database, directory=directory, interval=interval, keep_last=keep_last,
        app_version=app_version, reserve_mib=reserve_mib, margin_mib=margin_mib,
    )
    return created


def _backup_if_due_with_delay(database: str | Path, *, directory: str | Path | None,
                              interval: timedelta, keep_last: int,
                              app_version: str, reserve_mib: int,
                              margin_mib: int, critical_interval: timedelta | None = None,
                              keep_critical: int = 3, verification_cache=None) -> tuple[Path | None, float]:
    database = Path(database).resolve()
    if interval <= timedelta(0):
        raise ValueError("Backup interval must be positive")
    folder = backup_directory(database, directory)
    records = _recorded_backups(database, folder)
    cache = verification_cache if verification_cache is not None else {}

    def verified_record(reason=None):
        for stamp, item in records:
            if reason and item["reason"] != reason:
                continue
            path = folder / item["filename"]
            try:
                identity = (path.stat().st_mtime_ns, path.stat().st_size,
                            _manifest_path(path).stat().st_mtime_ns, item.get("sha256"))
                if cache.get(path) != identity:
                    verify_backup(path)
                    cache[path] = identity
                return stamp, item
            except (BackupError, OSError):
                continue
        return None

    now = datetime.now(timezone.utc)
    latest_auto = verified_record("auto")
    if latest_auto:
        remaining = interval - (now - latest_auto[0])
        if remaining > timedelta(0):
            if critical_interval:
                if critical_interval <= timedelta(0):
                    raise ValueError("Critical backup interval must be positive")
                stamp, latest = verified_record() or latest_auto
                wait = critical_interval - (now - stamp)
                if wait <= timedelta(0):
                    current = backup_critical.revision(database)
                    if current and current != latest.get("critical_revision"):
                        snapshot = create_backup(database, directory=directory, reason="critical",
                                                 keep_last=keep_critical, app_version=app_version,
                                                 reserve_mib=reserve_mib, margin_mib=margin_mib)
                        return snapshot, max(1.0, min(remaining, critical_interval).total_seconds())
                    wait = min(critical_interval, timedelta(minutes=5))
                remaining = min(remaining, wait)
            return None, max(1.0, remaining.total_seconds())
    created = create_backup(database, directory=directory, reason="auto", app_version=app_version,
                            keep_last=keep_last, reserve_mib=reserve_mib, margin_mib=margin_mib)
    return created, min(interval, critical_interval or interval).total_seconds()


class RuntimeDatabaseLock:
    """A process lifetime lock also prevents offline restore while CRM runs."""

    def __init__(self, database: str | Path):
        self.path = Path(database).resolve().with_name(Path(database).name + ".crm.lock")
        self.stream = None

    def __enter__(self) -> "RuntimeDatabaseLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise BackupError("Database lock path is a symlink")
        stream = self.path.open("a+b")
        try:
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError) as exc:
            stream.close()
            raise BackupError("CRM is running or this database is locked; stop it before restoring") from exc
        self.stream = stream
        return self

    def __exit__(self, _type, _value, _traceback) -> None:
        if self.stream is None:
            return
        try:
            self.stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
        finally:
            self.stream.close()
            self.stream = None


def _checkpoint_stopped_database(database: Path) -> None:
    if not database.exists():
        return
    with closing(sqlite3.connect(database, timeout=5)) as connection:
        result = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if result and result[0]:
            raise BackupError("SQLite WAL is busy; stop every process using this database")
    if any(database.with_name(database.name + suffix).exists() for suffix in ("-wal", "-shm")):
        raise BackupError("SQLite WAL files remain; close other database clients before restoring")


def restore_database(snapshot: str | Path, database: str | Path, *,
                     directory: str | Path | None = None, confirm_stopped: bool = False,
                     app_version: str = "unknown", reserve_mib: int = 1024,
                     margin_mib: int = 32) -> Path | None:
    """Restore a verified snapshot offline; return the preserved prior DB backup."""
    if not confirm_stopped:
        raise BackupError("Stop the CRM, then explicitly confirm it is stopped")
    snapshot = Path(snapshot)
    if snapshot.is_symlink():
        raise BackupError("Backup path is a symlink")
    snapshot = snapshot.resolve()
    database = Path(database).expanduser()
    if database.is_symlink():
        raise BackupError("Destination database path is a symlink")
    database = database.resolve()
    if snapshot == database:
        raise BackupError("Backup and destination cannot be the same file")
    verified_source = verify_backup(snapshot)
    if not database.parent.is_dir():
        raise BackupError("Destination folder does not exist")
    restore_budget = require_restore_space(snapshot, database, directory=directory,
                                           reserve_mib=reserve_mib, margin_mib=margin_mib)
    with RuntimeDatabaseLock(database):
        previous: Path | None = None
        if database.exists():
            if database.is_symlink() or not database.is_file():
                raise BackupError("Destination database is not a regular file")
            previous = create_backup(database, directory=directory, reason="before_restore",
                                     app_version=app_version, reserve_mib=reserve_mib,
                                     margin_mib=margin_mib)
            _checkpoint_stopped_database(database)
            prior_digest = _sha256(database)
        else:
            prior_digest = None
        staged = database.with_name(f".{database.name}.{secrets.token_hex(8)}.restore-partial")
        replaced = False
        try:
            _snapshot(snapshot, staged)
            if _sha256(snapshot) != verified_source["sha256"]:
                raise BackupError("Verified source changed while staging the replacement")
            protect_restored_database(staged, previous)
            _check_integrity(staged)
            _fsync_file(staged)
            if _free_bytes(database.parent) < restore_budget["reserve_bytes"]:
                raise BackupSpaceError("Restore staging would leave less than the free-space reserve")
            if prior_digest is not None and _sha256(database) != prior_digest:
                raise BackupError("Destination changed during restore preparation")
            if prior_digest is None and database.exists():
                raise BackupError("The new destination was created by another process")
            _checkpoint_stopped_database(database)
            if prior_digest is not None and _sha256(database) != prior_digest:
                raise BackupError("Destination changed before replacement")
            os.replace(staged, database)
            replaced = True
            _fsync_directory(database.parent)
            _check_integrity(database)
        except Exception as exc:
            staged.unlink(missing_ok=True)
            if replaced and previous is not None:
                rollback = database.with_name(f".{database.name}.{secrets.token_hex(8)}.rollback-partial")
                try:
                    _snapshot(previous, rollback)
                    os.replace(rollback, database)
                    _check_integrity(database)
                except Exception as rollback_exc:
                    rollback.unlink(missing_ok=True)
                    raise BackupError(f"Restore failed and automatic rollback failed; original snapshot remains at {previous}: {rollback_exc}") from exc
            elif replaced:
                database.unlink(missing_ok=True)
                _fsync_directory(database.parent)
            raise BackupError(f"Restore failed; prior database preserved as {previous or 'original destination'}: {exc}") from exc
        return previous


async def periodic_backup_loop(database: Path, *, directory: str | Path | None,
                               interval_hours: int, keep_last: int, app_version: str,
                               reserve_mib: int = 1024, margin_mib: int = 32,
                               critical_interval_minutes: int = 60, keep_critical: int = 3) -> None:
    interval = timedelta(hours=interval_hours)
    verification_cache = {}
    while True:
        retry_delay = interval.total_seconds()
        operation = asyncio.create_task(asyncio.to_thread(
            _backup_if_due_with_delay, database, directory=directory, interval=interval,
            keep_last=keep_last, app_version=app_version,
            critical_interval=timedelta(minutes=max(1, critical_interval_minutes)), keep_critical=keep_critical,
            verification_cache=verification_cache,
            reserve_mib=reserve_mib, margin_mib=margin_mib,
        ))
        try:
            created, retry_delay = await asyncio.shield(operation)
            if created:
                logger.info("Verified local CRM backup: %s", created.name)
        except asyncio.CancelledError:
            await operation
            raise
        except BackupSpaceError as exc:
            logger.warning("Local CRM backup deferred: %s", exc)
            retry_delay = min(interval.total_seconds(), 3600)
        except Exception:
            logger.exception("Local CRM backup failed; will retry")
            retry_delay = min(interval.total_seconds(), 3600)
        await asyncio.sleep(retry_delay)


def recovery_drill(snapshot: Path, *, scratch_parent: Path | None = None,
                   reserve_mib: int = 1024, margin_mib: int = 32) -> dict:
    """Run the actual restore on a fresh temporary path and compare business rows without printing them."""
    snapshot = snapshot.resolve()
    if scratch_parent:
        scratch_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="wbcrm-drill-", dir=scratch_parent) as scratch:
        restored = Path(scratch) / "restored.sqlite3"
        restore_database(snapshot, restored, confirm_stopped=True, reserve_mib=reserve_mib, margin_mib=margin_mib)
        guard = restoration_status(restored)
        if not guard["restore_held"] or guard["previous_available"]:
            raise BackupError("Restored database did not enter the expected protected state")
        with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)) as original:
            with closing(sqlite3.connect(restored.as_uri() + "?mode=ro", uri=True)) as result:
                tables = {row[0] for row in original.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "user_sessions" in tables:
                    columns = {row[1] for row in result.execute("PRAGMA table_info(user_sessions)")}
                    where = " WHERE revoked_at IS NULL" if "revoked_at" in columns else ""
                    if result.execute("SELECT 1 FROM user_sessions" + where + " LIMIT 1").fetchone():  # nosec B608 - identifiers are module constants or quoted, values are bound
                        raise BackupError("Restored database contains an active browser session")
                if "internal_wb_bridge_sessions" in tables:
                    if result.execute("SELECT 1 FROM internal_wb_bridge_sessions "
                                      "WHERE invalidated_at IS NULL LIMIT 1").fetchone():
                        raise BackupError("Restored database contains an active bridge session")
                groups = {}
                # Imported evidence is backed up too. Verify it explicitly,
                # without turning every import into a critical-change trigger.
                recovery_groups = {**backup_critical.GROUPS,
                    "wb_chats": ("chats",),
                    "wb_questions": ("question_snapshots",),
                    "wb_products": ("product_snapshots",),
                    "wb_sales": ("sales_report_operations",),
                    "wb_orders": ("order_snapshots", "order_feed_snapshots", "official_order_feed_snapshots"),
                    "wb_returns": ("return_snapshots", "return_history_snapshots")}
                for group, names in recovery_groups.items():
                    present = sorted(tables.intersection(names))
                    rows = 0
                    for table in present:
                        columns = original.execute(f'PRAGMA table_info("{table}")').fetchall()
                        keys = [col[1] for col in sorted(columns, key=lambda col: col[5]) if col[5]]
                        order = ",".join('"' + key.replace('"', '""') + '"' for key in keys) or "rowid"
                        query = f'SELECT * FROM "{table}" ORDER BY {order}'  # nosec B608 - identifiers are module constants or quoted, values are bound
                        before, after = original.execute(query), result.execute(query)
                        while True:
                            chunk = before.fetchmany(128)
                            restored_chunk = after.fetchmany(128)
                            if table == "cabinet_write_permissions":
                                enabled_index = next(col[0] for col in columns if col[1] == "enabled")
                                chunk = [tuple(0 if i == enabled_index else value for i, value in enumerate(row))
                                         for row in chunk]
                            if chunk != restored_chunk:
                                raise BackupError(f"Restored content differs in {table}")
                            if not chunk:
                                break
                            rows += len(chunk)
                    groups[group] = {"tables": len(present), "rows": rows, "missing": sorted(set(names) - tables)}
        return {"integrity": "ok", "restore_held": True, "previous_available": False,
                "active_sessions": 0, "groups": groups}


def temporary_recovery_drill(database: Path, *, scratch_parent: Path,
                             reserve_mib: int = 1024, margin_mib: int = 32) -> dict:
    """Verify a transient snapshot without publishing or rotating operational backups."""
    # The installer provisions tmp. Do not create a new persistent fallback on
    # another volume if it has gone missing.
    with tempfile.TemporaryDirectory(prefix="wbcrm-check-", dir=scratch_parent) as scratch:
        # create_backup() also updates the operational success/failure status
        # and rotates manual backups. Neither is appropriate for a rehearsal.
        snapshot = _create_backup(database, directory=scratch, reserve_mib=reserve_mib,
                                  margin_mib=margin_mib)
        return recovery_drill(snapshot, scratch_parent=Path(scratch),
                              reserve_mib=reserve_mib, margin_mib=margin_mib)


def main() -> None:
    parser = argparse.ArgumentParser(description="Local verified SQLite backup and offline restore")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="Create a verified SQLite snapshot")
    create.add_argument("--database", required=True, type=Path)
    create.add_argument("--directory", type=Path)
    verify = commands.add_parser("verify", help="Check a CRM snapshot and manifest")
    verify.add_argument("--backup", required=True, type=Path)
    restore = commands.add_parser("restore", help="Restore only after the CRM has stopped")
    restore.add_argument("--backup", required=True, type=Path)
    restore.add_argument("--database", required=True, type=Path)
    restore.add_argument("--directory", type=Path)
    restore.add_argument("--confirm-stopped", action="store_true", required=True)
    drill = commands.add_parser("drill", help="Restore into a temporary directory, compare critical rows, then remove it")
    drill.add_argument("--backup", required=True, type=Path)
    drill.add_argument("--scratch-parent", type=Path)
    status = commands.add_parser("restore-status", help="Check offline recovery state")
    status.add_argument("--database", required=True, type=Path)
    resume = commands.add_parser("resume-sends", help="Release the global hold after independent reconciliation")
    resume.add_argument("--database", required=True, type=Path)
    resume.add_argument("--restore-id", required=True)
    resume.add_argument("--confirm-stopped", action="store_true", required=True)
    resume.add_argument("--confirm-reconciled", action="store_true", required=True)
    args = parser.parse_args()
    try:
        if args.command == "create":
            print(f"backup={create_backup(args.database, directory=args.directory)}")
        elif args.command == "verify":
            data = verify_backup(args.backup)
            print(f"verified={args.backup} created_at={data['created_at']} version={data['app_version']}")
        elif args.command == "drill":
            print(json.dumps(recovery_drill(args.backup, scratch_parent=args.scratch_parent)))
        elif args.command == "restore-status":
            print(json.dumps(restoration_status(args.database)))
        elif args.command == "resume-sends":
            release_after_reconciliation(args.database, args.restore_id, confirm_reconciled=args.confirm_reconciled,
                                         confirm_stopped=args.confirm_stopped)
            print("Global recovery hold released; historical duplicate attempts remain blocked.")
        else:
            prior = restore_database(args.backup, args.database, directory=args.directory,
                                     confirm_stopped=args.confirm_stopped)
            print(f"restored={args.database} previous={prior}")
            print(json.dumps(restoration_status(args.database)))
    except (BackupError, OSError, sqlite3.Error) as exc:
        parser.exit(2, f"Backup error: {exc}\n")


if __name__ == "__main__":
    main()
