"""Persist the offline reconciliation boundary in the replacement database."""
from __future__ import annotations

import sqlite3
import json
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text


BLOCK_COLUMNS = "account_id, kind, object_id, intent_id"
RECEIPTS = {
    "reply_action_logs": ("account_id, kind, source_id, '', ''", ""),
    "return_action_logs": ("account_id, 'return', request_number, '', requested_at || ':' || action || ':' || status",
                           " WHERE status != 'refused'"),
    "chat_send_receipts": ("account_id, 'chat', wb_chat_id, request_id, ''", ""),
    # A paid attempt is identified by its binding key, including operation and revision.
    "pult_draft_jobs": ("account_id, 'pult_ai', wb_id, key, ''", ""),
    "crm_restore_blocks": (BLOCK_COLUMNS + ", ''", ""),
}


def _tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _receipt_keys(db):
    tables = _tables(db)
    keys = set()
    for table, (projection, where) in RECEIPTS.items():
        if table in tables:
            keys.update(db.execute(f"SELECT {projection} FROM {table}{where}"))  # nosec B608 - identifiers are module constants or quoted, values are bound
    return keys


def _keep_current_login_security(staged, previous):
    """Do not resurrect passwords, permissions or spent codes on a local rollback.

    Only carry credentials for exactly the same identity, including its creation
    instant. Never join a different installation's users by numeric ID alone.
    """
    fields = {"id", "login", "created_at", "password_salt", "password_hash", "active", "role"}
    old = {row[1] for row in staged.execute("PRAGMA table_info(users)")}
    current = {row[1] for row in previous.execute("PRAGMA table_info(users)")}
    if not fields <= old or not fields <= current or "two_factor_json" not in current:
        return
    if "two_factor_json" not in old:
        staged.execute("ALTER TABLE users ADD COLUMN two_factor_json TEXT")
    manager = "SELECT 1 FROM users WHERE role='manager' AND active=1 LIMIT 1"
    had_manager = staged.execute(manager).fetchone()
    for salt, digest, active, role, factor, uid, login, created in previous.execute(
        "SELECT password_salt, password_hash, active, role, two_factor_json, id, login, created_at FROM users"
    ):
        staged.execute(
            "UPDATE users SET password_salt=?, password_hash=?, active=?, role=?, two_factor_json=? "
            "WHERE id=? AND login=? AND created_at=?",
            (salt, digest, active, role, factor, uid, login, created),
        )
    if had_manager and not staged.execute(manager).fetchone():
        from .local_backup import BackupError
        raise BackupError("В этой копии больше нет действующего руководителя. Выберите копию с текущим администратором.")
    _keep_current_owner_access(staged, previous)
    same = _same_identities(staged, previous)
    tables = _tables(previous)
    if "ecomos_bindings" in tables:
        _ensure_table(staged, previous, "ecomos_bindings")
        links = previous.execute("SELECT team_id,ecomos_user_id,user_id,created_at FROM ecomos_bindings")
        staged.executemany("INSERT INTO ecomos_bindings(team_id,ecomos_user_id,user_id,created_at) VALUES (?,?,?,?)",
                           (row for row in links if row[2] in same))
    if "user_pult_grants" in tables:
        _ensure_table(staged, previous, "user_pult_grants")
        grants = previous.execute("SELECT user_id, capability FROM user_pult_grants")
        staged.executemany("INSERT INTO user_pult_grants(user_id, capability) VALUES (?, ?)",
                           (row for row in grants if row[0] in same))
    if "crm_owner" in tables and previous.execute("SELECT 1 FROM crm_owner").fetchone():
        unmatched = ((uid,) for (uid,) in staged.execute("SELECT id FROM users").fetchall() if uid not in same)
        staged.executemany("UPDATE users SET active=0 WHERE id=?", unmatched)


OWNER_TABLES = ("crm_owner", "user_access_profiles", "owner_telegram_factors")


def _same_identities(staged, previous) -> set[int]:
    current = set(previous.execute("SELECT id, login, created_at FROM users"))
    return {row[0] for row in staged.execute("SELECT id, login, created_at FROM users") if row in current}


def _ensure_table(staged, previous, table) -> None:
    if table in _tables(staged):
        return
    for (sql,) in previous.execute("SELECT sql FROM sqlite_master WHERE tbl_name=? AND sql IS NOT NULL "
                                   "ORDER BY type='index'", (table,)):
        staged.execute(sql)


def _keep_current_owner_access(staged, previous):
    """The current owner, granted permissions and the owner's sign-in channel win over the copy."""
    tables = _tables(previous)
    if "owner_code_challenges" in _tables(staged):
        staged.execute("DELETE FROM owner_code_challenges")
    if not set(OWNER_TABLES) <= tables:
        staged_tables = _tables(staged)
        if any(staged.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()  # nosec B608 - module constant
               for table in OWNER_TABLES if table in staged_tables):
            from .local_backup import BackupError
            raise BackupError("Текущая база не содержит полных данных доступа. Восстановление требует проверки.")
        return
    same = _same_identities(staged, previous)
    for table in OWNER_TABLES:
        _ensure_table(staged, previous, table)
        columns = [row[1] for row in previous.execute(f"PRAGMA table_info({table})")]  # nosec B608 - module constant
        if set(columns) - {row[1] for row in staged.execute(f"PRAGMA table_info({table})")}:  # nosec B608
            from .local_backup import BackupError
            raise BackupError("Таблица доступа в копии устарела. Выберите копию, созданную этой версией CRM.")
        names, marks = ", ".join(columns), ", ".join("?" for _ in columns)
        key = "user_id"
        if table == "crm_owner":
            staged.execute("DELETE FROM crm_owner")
        else:
            staged.executemany(f"DELETE FROM {table} WHERE {key}=?", ((uid,) for uid in same))  # nosec B608
        for row in previous.execute(f"SELECT {names} FROM {table}"):  # nosec B608 - identifiers are module constants
            values = dict(zip(columns, row))
            if values[key] in same:
                staged.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", row)  # nosec B608
    owner = previous.execute("SELECT user_id FROM crm_owner").fetchone()
    if owner and not staged.execute("SELECT 1 FROM crm_owner").fetchone():
        from .local_backup import BackupError
        raise BackupError("В этой копии нет текущего владельца CRM. Выберите копию, где он уже есть.")


def protect_restored_database(staged: Path, previous: Path | None) -> None:
    with closing(sqlite3.connect(staged)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS crm_restore_blocks (
            account_id TEXT NOT NULL, kind TEXT NOT NULL, object_id TEXT NOT NULL, intent_id TEXT NOT NULL,
            PRIMARY KEY (account_id,kind,object_id,intent_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS crm_restore_guard (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), restore_id TEXT NOT NULL, restored_at TEXT NOT NULL,
            previous_available INTEGER NOT NULL, released_at TEXT, prior_sources TEXT NOT NULL)""")
        prior_sources = []
        # A snapshot cannot prove that a grant is still valid. Reapply only verified
        # current grants below, even when the previous installation predates the pult.
        # A restore must not resurrect old SSO challenges, sessions or employee links.
        for table in ("ecomos_attempts", "ecomos_sessions", "ecomos_bindings"):
            if table in _tables(db):
                db.execute(f"DELETE FROM {table}")
        if "user_pult_grants" in _tables(db):
            db.execute("DELETE FROM user_pult_grants")
        if previous is not None:
            with closing(sqlite3.connect(previous.as_uri() + "?mode=ro", uri=True)) as prior:
                _keep_current_login_security(db, prior)
                prior_sources = sorted((_tables(prior) & RECEIPTS.keys()) - {"crm_restore_blocks"})
                additional = _receipt_keys(prior) - _receipt_keys(db)
                db.executemany("INSERT OR IGNORE INTO crm_restore_blocks VALUES (?,?,?,?)",
                               (row[:4] for row in additional))
        db.execute("INSERT OR REPLACE INTO crm_restore_guard VALUES (1,?,?,?,NULL,?)",
                   (str(uuid4()), datetime.now(timezone.utc).isoformat(), int(previous is not None), json.dumps(prior_sources)))
        # The snapshot preserves the confirmed cabinet, but cannot attest to a running bridge.
        # Keep the old UUIDs as revoked so delayed messages cannot revive their sessions.
        if "internal_wb_bridge_sessions" in _tables(db):
            db.execute("UPDATE internal_wb_bridge_sessions SET invalidated_at=CURRENT_TIMESTAMP WHERE invalidated_at IS NULL")
            if "infrastructure_incidents" in _tables(db):
                db.execute("""UPDATE infrastructure_incidents SET open_key=NULL, resolved_at=CURRENT_TIMESTAMP,
                              issue_code='capture_heartbeat_restore' WHERE open_key IS NOT NULL AND issue_code='capture_heartbeat_stale'""")
        if "crm_backup_revision" in _tables(db):
            db.execute("UPDATE crm_backup_revision SET lineage=hex(randomblob(16)) WHERE singleton=1")
        if "cabinet_write_permissions" in _tables(db):
            db.execute("UPDATE cabinet_write_permissions SET enabled=0 WHERE enabled != 0")
        if "user_sessions" in _tables(db):
            columns = {row[1] for row in db.execute("PRAGMA table_info(user_sessions)")}
            if "revoked_at" in columns:
                db.execute("UPDATE user_sessions SET revoked_at=CURRENT_TIMESTAMP WHERE revoked_at IS NULL")
            else:
                db.execute("DELETE FROM user_sessions")


def restoration_status(database: Path) -> dict:
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return read_restoration_status(db)


def read_restoration_status(db):
    tables = _tables(db)
    if "crm_restore_guard" not in tables and "crm_restore_blocks" not in tables:
        return {"restore_held": False, "restore_id": None}
    row = db.execute("SELECT restore_id,restored_at,previous_available,released_at,prior_sources FROM crm_restore_guard "
                     "WHERE singleton=1").fetchone()
    if row is None or "crm_restore_blocks" not in tables:
        raise ValueError("Restore protection record is incomplete")
    return {"restore_held": row[3] is None, "restore_id": row[0], "restored_at": row[1],
            "previous_available": bool(row[2]), "released_at": row[3], "prior_receipt_tables": json.loads(row[4]),
            "protected_attempts": db.execute("SELECT COUNT(*) FROM crm_restore_blocks").fetchone()[0]}


def release_after_reconciliation(database: Path, restore_id: str, *, confirm_reconciled: bool, confirm_stopped: bool):
    from .local_backup import BackupError, RuntimeDatabaseLock
    if not confirm_stopped or not confirm_reconciled or not database.is_file() or database.is_symlink():
        raise BackupError("Stop CRM and confirm the independent reconciliation first")
    with RuntimeDatabaseLock(database), closing(sqlite3.connect(database)) as db, db:
        status = read_restoration_status(db)
        if not status["restore_held"] or status["restore_id"] != restore_id:
            raise BackupError("Restore ID does not match the current held restoration")
        db.execute("UPDATE crm_restore_guard SET released_at=? WHERE singleton=1 AND restore_id=?",
                   (datetime.now(timezone.utc).isoformat(), restore_id))


def _guard_row(db):
    if db.get_bind().dialect.name != "sqlite":
        return
    tables = db.execute(text("SELECT name FROM sqlite_master WHERE type='table' "
                             "AND name IN ('crm_restore_guard','crm_restore_blocks')")).scalars().all()
    if not tables:
        return
    if len(tables) == 2:
        row = db.execute(text("SELECT restore_id,released_at FROM crm_restore_guard WHERE singleton=1")).first()
        if row:
            return row
    raise HTTPException(423, "Требуется проверка защиты восстановленной базы")


def current_restore_epoch(db):
    row = _guard_row(db)
    return row.restore_id if row else None


def check_external_send(db, account_id: str, kind: str, object_id: str, intent_id: str = "",
                        restore_epoch: str | None = None, *, preparing: bool = False):
    row = _guard_row(db)
    if row is None:
        if restore_epoch is not None:
            raise HTTPException(409, "Выбранная база изменилась. Откройте карточку заново")
        return
    if not row.released_at:
        raise HTTPException(423, "После восстановления отправки приостановлены до сверки с WB")
    if not preparing and restore_epoch != row.restore_id:
        raise HTTPException(409, "Попытка подготовлена до восстановления. Сверьте данные WB и заново откройте карточку")
    params = dict(account_id=account_id, kind=kind, object_id=object_id, intent_id=intent_id)
    if db.scalar(text("SELECT 1 FROM crm_restore_blocks WHERE account_id=:account_id AND kind=:kind "
                      "AND object_id=:object_id AND intent_id=:intent_id"), params):
        raise HTTPException(409, "До восстановления уже была попытка отправки. Повтор остановлен")
    return row.restore_id
