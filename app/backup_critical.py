"""Track committed changes that need a shorter backup interval than ordinary imports."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path


GROUPS = {
    "reports": ("manager_reports", "manager_report_revisions", "report_period_notes",
                "daily_report_snapshots", "daily_report_schedule"),
    "finance": ("manager_report_operations",),
    "review_history": ("review_snapshots", "review_versions", "review_rating_assessments",
                       "seller_feedback_snapshots", "seller_feedback_history"),
    "settings": ("accounts", "cabinet_registrations", "cabinet_read_bindings", "cabinet_read_activations", "cabinet_write_permissions", "cabinet_write_permission_events", "internal_wb_account_bindings", "reply_templates", "ai_settings", "ai_setting_changes",
                 "ai_unavailable_policy_changes", "negative_threshold_changes", "negative_reasons", "return_deadline_changes"),
    "classifications": ("negative_review_classifications", "negative_review_classification_revisions"),
    "users": ("users", "user_access_events", "ecomos_bindings"),
    "receipts": ("reply_action_logs", "return_action_logs", "chat_send_receipts"),
    "chat_messages": ("messages",),
    "drafts": ("reply_drafts", "chat_notes", "ai_work_items", "ai_work_requests",
               "imported_review_suggestions"),
    "read_progress": ("sync_state", "return_scan_progress"),
}
# Snapshots and cursors change on ordinary polling. ReviewVersion records substantive
# history. Sent chat receipts track manual sends without triggering on inbound messages.
WATCH = set().union(*GROUPS.values()) - {
    "review_snapshots", "messages", "sync_state", "return_scan_progress", "user_access_events",
}
EVENTS = ("INSERT", "UPDATE", "DELETE")
IMPORTANT_COLUMNS = {"accounts": ("id", "name", "token_env", "enabled"),
                     "internal_wb_account_bindings": ("account_id", "supplier_id", "confirmed_at")}
REVISION_TABLE = "crm_backup_revision"


def trigger_names(tables):
    return {f"crm_backup_{table}_{event.lower()}" for table in WATCH.intersection(tables) for event in EVENTS}


def install_tracking(connection, tables):
    connection.exec_driver_sql(f"CREATE TABLE IF NOT EXISTS {REVISION_TABLE} "
                               "(singleton INTEGER PRIMARY KEY CHECK(singleton=1), lineage TEXT NOT NULL, "
                               "revision INTEGER NOT NULL)")
    connection.exec_driver_sql(f"INSERT OR IGNORE INTO {REVISION_TABLE} VALUES(1,hex(randomblob(16)),0)")
    for table in sorted(WATCH.intersection(tables)):
        for event in EVENTS:
            clause = event
            condition = ""
            if event == "UPDATE" and table in IMPORTANT_COLUMNS:
                fields = IMPORTANT_COLUMNS[table]
                clause += " OF " + ", ".join(fields)
                condition = "WHEN " + " OR ".join(f"OLD.{field} IS NOT NEW.{field}" for field in fields)
            connection.exec_driver_sql(f"CREATE TRIGGER IF NOT EXISTS crm_backup_{table}_{event.lower()} "  # nosec B608 - identifiers are module constants or quoted, values are bound
                                       f"AFTER {clause} ON {table} {condition} BEGIN UPDATE {REVISION_TABLE} "
                                       "SET revision=revision+1 WHERE singleton=1; END")


def revision(path: Path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                          (REVISION_TABLE,)).fetchone():
            return None
        row = db.execute(f"SELECT lineage,revision FROM {REVISION_TABLE} WHERE singleton=1").fetchone()  # nosec B608 - identifiers are module constants or quoted, values are bound
        return list(row) if row else None
