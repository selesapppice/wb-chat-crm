"""Transactional SQLite change tracking for the chat-list protocol."""

import base64
import hashlib
import hmac
import json
import secrets
import zlib

from sqlalchemy import text


_SECRET = secrets.token_bytes(32)
DEPENDENCIES = (
    "messages", "chat_notes", "manager_reports", "product_snapshots",
    "order_snapshots", "review_snapshots", "return_snapshots", "return_history_snapshots",
)
TABLES = {"chat_list_clock", "chat_list_changes"}
TABLE_DEFINITIONS = {
    "chat_list_clock": "CREATE TABLE chat_list_clock "
        "(id INTEGER PRIMARY KEY CHECK(id=1), seq INTEGER NOT NULL, invalidated INTEGER NOT NULL)",
    "chat_list_changes": "CREATE TABLE chat_list_changes "
        "(account_id TEXT NOT NULL, chat_id INTEGER NOT NULL, seq INTEGER NOT NULL, "
        "PRIMARY KEY(account_id, chat_id))",
}
TRIGGERS = {
    *(f"chat_list_{table}_{event}" for table in DEPENDENCIES for event in ("ai", "au", "ad")),
    *(f"chat_list_accounts_{event}" for event in ("ai", "au", "ad")),
    *(f"chat_list_chats_{event}" for event in ("ai", "au", "ad")),
}


def trigger_definitions():
    definitions = {}
    invalidate = "UPDATE chat_list_clock SET seq=seq+1, invalidated=seq+1 WHERE id=1;"
    for table in (*DEPENDENCIES, "accounts"):
        for suffix, event in (("ai", "INSERT"), ("au", "UPDATE"), ("ad", "DELETE")):
            if table == "accounts" and event == "UPDATE":
                event = "UPDATE OF id, name"
            name = f"chat_list_{table}_{suffix}"
            definitions[name] = f"CREATE TRIGGER {name} AFTER {event} ON {table} BEGIN {invalidate} END"
    definitions["chat_list_chats_ai"] = f"CREATE TRIGGER chat_list_chats_ai AFTER INSERT ON chats BEGIN {invalidate} END"
    record = (
        "INSERT INTO chat_list_changes(account_id,chat_id,seq) "
        "VALUES (OLD.account_id, OLD.id, (SELECT seq FROM chat_list_clock WHERE id=1)) "
        "ON CONFLICT(account_id,chat_id) DO UPDATE SET seq=excluded.seq;"
    )
    definitions["chat_list_chats_ad"] = (
        "CREATE TRIGGER chat_list_chats_ad AFTER DELETE ON chats BEGIN "
        f"UPDATE chat_list_clock SET seq=seq+1 WHERE id=1; {record} END")
    definitions["chat_list_chats_au"] = (
        "CREATE TRIGGER chat_list_chats_au AFTER UPDATE ON chats BEGIN "
        "UPDATE chat_list_clock SET seq=seq+1, invalidated=CASE "
        "WHEN OLD.id IS NOT NEW.id OR OLD.account_id IS NOT NEW.account_id "
        "OR OLD.wb_chat_id IS NOT NEW.wb_chat_id THEN seq+1 ELSE invalidated END WHERE id=1; "
        f"{record} END")
    return definitions


def install(connection):
    for sql in TABLE_DEFINITIONS.values():
        connection.exec_driver_sql(sql.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    tables = dict(connection.exec_driver_sql(
        "SELECT name, sql FROM sqlite_master WHERE type='table' AND name LIKE 'chat_list_%'").all())
    if any(tables.get(name) != sql for name, sql in TABLE_DEFINITIONS.items()):
        raise RuntimeError("Unexpected chat list tracking schema")
    connection.exec_driver_sql("INSERT OR IGNORE INTO chat_list_clock VALUES (1, 0, 0)")
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_chat_list_changes_seq ON chat_list_changes(account_id, seq)")
    existing = dict(connection.exec_driver_sql(
        "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name LIKE 'chat_list_%'").all())
    repaired = False
    for name, sql in trigger_definitions().items():
        if existing.get(name) != sql:
            connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS {name}")
            connection.exec_driver_sql(sql)
            repaired = True
    if repaired:
        connection.exec_driver_sql("UPDATE chat_list_clock SET seq=seq+1, invalidated=seq+1 WHERE id=1")


def snapshot(db):
    if db.get_bind().dialect.name != "sqlite":
        return None
    definitions = dict(db.execute(text(
        "SELECT name, sql FROM sqlite_master WHERE type IN ('table', 'trigger') "
        "AND name LIKE 'chat_list_%'")).all())
    if any(definitions.get(name) != sql for name, sql in
           {**TABLE_DEFINITIONS, **trigger_definitions()}.items()):
        return None
    row = db.execute(text("SELECT seq, invalidated FROM chat_list_clock WHERE id=1")).first()
    version = db.execute(text("PRAGMA schema_version")).scalar_one()
    return (int(row.seq), int(row.invalidated), int(version)) if row else None


def token(account, sequence, eligible, demo, schema_version, limit=0, window=()):
    raw = zlib.compress(json.dumps(
        [account, sequence, eligible, demo, schema_version, limit, list(window)], separators=(",", ":")
    ).encode())
    signed = raw + hmac.digest(_SECRET, raw, hashlib.sha256)
    return base64.urlsafe_b64encode(signed).decode().rstrip("=")


def read_token(value, account, demo):
    try:
        signed = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        raw, signature = signed[:-32], signed[-32:]
        if not hmac.compare_digest(signature, hmac.digest(_SECRET, raw, hashlib.sha256)):
            return None
        token_account, seq, eligible, token_demo, version, limit, window = json.loads(zlib.decompress(raw))
        if (token_account != account or token_demo is not demo or type(seq) is not int
                or seq < 0 or type(eligible) is not bool or type(version) is not int
                or type(limit) is not int or not isinstance(window, list)
                or any(type(item) is not int or item <= 0 for item in window)
                or len(set(window)) != len(window)
                or (eligible and (limit < 50 or limit > 500 or len(window) > limit))
                or (not eligible and (limit != 0 or window))):
            return None
        return seq, eligible, version, limit, window
    except (ValueError, TypeError, UnicodeDecodeError, zlib.error):
        return None
