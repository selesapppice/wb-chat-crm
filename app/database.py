from __future__ import annotations

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


settings = get_settings()
engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False} if settings.database_url.startswith("sqlite") else {},
    pool_pre_ping=True,
    **({"pool_size": 10, "max_overflow": 20} if settings.database_url.startswith("sqlite:///") and ":memory:" not in settings.database_url else {}),
)


if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def chat_card_migration_accounts(configured, execute) -> tuple[str, ...]:
    """One scope for raw SQLite preflight and the subsequent schema migration."""
    from .account_registry import LEGACY_ACCOUNT_IDS

    # ensure_accounts reconciles legacy enabled flags *after* migration.
    # Preserve configured seeds, then add opted-in cabinets with a real archive.
    ids = dict.fromkeys(configured)
    for account_id, registered, activated in execute("""
            SELECT a.id, r.account_id, x.enabled FROM accounts AS a
            LEFT JOIN cabinet_registrations AS r ON r.account_id = a.id
            LEFT JOIN cabinet_read_activations AS x ON x.account_id = a.id
            WHERE a.enabled AND (r.account_id IS NOT NULL OR x.enabled)
              AND EXISTS (SELECT 1 FROM messages AS m
                          JOIN chats AS c ON c.id = m.chat_id AND c.account_id = m.account_id
                          WHERE m.account_id = a.id AND NOT c.is_demo)
            ORDER BY a.id"""):
        include = activated if account_id in LEGACY_ACCOUNT_IDS else registered is not None
        if include:
            ids[account_id] = None
    return tuple(ids)


def create_schema() -> None:
    from . import models, question_repository, review_ai_import  # noqa: F401 - register local tables

    Base.metadata.create_all(engine)
    if settings.database_url.startswith("sqlite"):
        migrate_sqlite_schema(engine)
        ensure_message_search(engine)
    # Existing F/G aggregates predate the history table. Seed them once, then
    # subsequent complete scans append their own daily observations.
    from .seller_feedback_repository import backfill_fg_history
    from .report_operations import backfill_report_history
    from .negative_events import backfill_negative_events
    from .return_f12 import migrate_return_seller
    from .chat_cards import backfill_chat_cards
    with SessionLocal() as session:
        if engine.dialect.name == "sqlite":
            migrate_return_seller(session)
        if not settings.demo_mode:
            accounts = chat_card_migration_accounts(settings.active_account_ids, session.connection().exec_driver_sql)
            for account_id in accounts:
                backfill_chat_cards(session, account_id)
        backfill_fg_history(session)
        backfill_report_history(session)
        backfill_negative_events(session)
        session.commit()
    refresh_statistics()


# Without these, account_data_revision and the sync-log lookups scan whole tables on every poll.
PERFORMANCE_INDEXES = (
    ("ix_messages_account_buyer_time", "messages", "account_id, sender, occurred_at, id"),
    ("ix_review_snapshots_account_updated", "review_snapshots", "account_id, updated_at"),
    # review_revision() runs on every poll; without it max(last_seen_at) reads every review row.
    ("ix_review_snapshots_account_seen", "review_snapshots", "account_id, last_seen_at"),
    ("ix_sync_logs_account_started", "sync_logs", "account_id, started_at"),
)


def ensure_message_search(target_engine) -> bool:
    """Триграммный FTS5 по сообщениям: быстрый предфильтр, точное совпадение всё равно проверяет REGEXP."""
    if target_engine.dialect.name != "sqlite":
        return False
    try:
        with target_engine.begin() as connection:
            exists_already = connection.exec_driver_sql(
                "SELECT 1 FROM sqlite_master WHERE name='messages_fts'").first() is not None
            connection.exec_driver_sql(
                "CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5("
                "text, content='messages', content_rowid='id', tokenize='trigram')")
            connection.exec_driver_sql(
                "CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN "
                "INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text); END")
            connection.exec_driver_sql(
                "CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN "
                "INSERT INTO messages_fts(messages_fts, rowid, text) VALUES ('delete', old.id, old.text); END")
            connection.exec_driver_sql(
                "CREATE TRIGGER IF NOT EXISTS messages_fts_au AFTER UPDATE OF text ON messages BEGIN "
                "INSERT INTO messages_fts(messages_fts, rowid, text) VALUES ('delete', old.id, old.text); "
                "INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text); END")
            if not exists_already:
                connection.exec_driver_sql("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")
        return True
    except Exception:
        return False


def message_search_ready() -> bool:
    if engine.dialect.name != "sqlite":
        return False
    with engine.connect() as connection:
        return connection.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE name='messages_fts'").first() is not None


def refresh_statistics() -> None:
    """Planner statistics: without them SQLite picks scans that took minutes on review/return filters."""
    if not engine.dialect.name == "sqlite":
        return
    with engine.connect() as connection:
        connection.exec_driver_sql("ANALYZE")
        connection.commit()


def prune_sync_logs(days: int = 30) -> int:
    """sync_logs растёт каждые 20 с на кабинет и нигде не чистился."""
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import delete
    from .models import SyncLog
    with SessionLocal() as session:
        result = session.execute(delete(SyncLog).where(
            SyncLog.started_at < datetime.now(timezone.utc) - timedelta(days=days)))
        session.commit()
        return result.rowcount or 0


def migrate_sqlite_schema(target_engine) -> None:
    from .sales_report_migration import migrate_sales_report_key
    migrate_sales_report_key(target_engine)
    from .return_links import LOOKUP_INDEXES
    # create_all does not add columns to an existing v0.4.2 SQLite database.
    # Nullable/defaulted additions are applied idempotently without rebuilding tables.
    additions = {
        "users": {"visible_accounts_json": "TEXT", "two_factor_json": "TEXT"},
        "question_snapshots": {"wb_indicators": "TEXT", "wb_indicators_at": "DATETIME", "answer_evidence": "VARCHAR(20)"},
        "seller_feedback_snapshots": {"counted_stars_json": "TEXT"},
        "seller_feedback_history": {"counted_stars_json": "TEXT"},
        "messages": {"actor_user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL"},
        "sales_report_operations": {"retail_price_with_disc": "VARCHAR(32)", "spp": "VARCHAR(16)"},
        "reply_action_logs": {"audience": "VARCHAR(12) NOT NULL DEFAULT 'public'"},
        "review_snapshots": {
            "status_code": "VARCHAR(40) NOT NULL DEFAULT 'unknown'",
            "status_raw": "VARCHAR(200)",
            "status_source": "VARCHAR(30)",
            "status_explicit": "BOOLEAN NOT NULL DEFAULT 0",
            "status_observed_at": "DATETIME",
            "first_seen_at": "DATETIME",
            "last_seen_at": "DATETIME",
            "media_json": "TEXT NOT NULL DEFAULT '{}'",
            "seller_answer_text": "TEXT",
            "seller_answer_status": "VARCHAR(100)",
            "seller_answer_updated_at": "DATETIME",
        },
        "review_versions": {
            "status_raw": "VARCHAR(200)",
            "source": "VARCHAR(30) NOT NULL DEFAULT 'official'",
            "rating": "INTEGER",
        },
        "internal_wb_observations": {
            "request_json": "TEXT NOT NULL DEFAULT '{}'",
            "last_observed_at": "DATETIME",
        },
        "reply_templates": {
            "kind": "VARCHAR(12) NOT NULL DEFAULT 'chat'",
        },
        "return_snapshots": {
            "source": "VARCHAR(40) NOT NULL DEFAULT 'official'",
            "read_only": "BOOLEAN NOT NULL DEFAULT 0",
        },
        "order_feed_snapshots": {
            "product_photo_url": "VARCHAR(500)",
            "feedback_rating_raw": "FLOAT",
            "product_rating_raw": "FLOAT",
        },
        "official_order_feed_snapshots": {"currency": "VARCHAR(3)"},
        "manager_reports": {
            "replacement_feedback_id": "VARCHAR(180)",
            "author_user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
            "follow_up_handled_at": "DATETIME",
            "follow_up_message_id": "INTEGER",
            "follow_up_received_at": "DATETIME",
            "follow_up_pending": "BOOLEAN NOT NULL DEFAULT 0",
            "excluded_from_statistics": "BOOLEAN NOT NULL DEFAULT 0",
        },
        "manager_report_revisions": {
            "actor_user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
        },
        "sync_state": {
            "last_success_at": "DATETIME",
            "last_result_count": "INTEGER",
            "last_changed": "BOOLEAN",
        },
    }
    with target_engine.begin() as connection:
        inspector = inspect(connection)
        table_names = set(inspector.get_table_names())
        if "internal_wb_account_bindings" in table_names and "internal_wb_bridge_sessions" not in table_names:
            from .models import InternalWbBridgeSession
            InternalWbBridgeSession.__table__.create(connection)
        from .backup_critical import install_tracking
        install_tracking(connection, table_names)
        for table_name, indexes in LOOKUP_INDEXES.items():
            if table_name not in table_names:
                continue
            columns = {column["name"] for column in inspector.get_columns(table_name)}
            required = "order_id" if table_name == "order_snapshots" else "raw_json"
            if {"account_id", required} <= columns:
                for index_name, expression in indexes.items():
                    connection.exec_driver_sql(
                        f"CREATE INDEX IF NOT EXISTS {index_name} ON {table_name}(account_id, {expression})"
                    )
        for index_name, table_name, columns in PERFORMANCE_INDEXES:
            if table_name in table_names:
                present = {column["name"] for column in inspector.get_columns(table_name)}
                if {part.strip() for part in columns.split(",")} <= present:
                    connection.exec_driver_sql(f"CREATE INDEX IF NOT EXISTS {index_name} ON {table_name}({columns})")
        if "manager_reports" in table_names:
            duplicates = connection.execute(text("""
                SELECT account_id, chat_id FROM manager_reports
                GROUP BY account_id, chat_id HAVING COUNT(*) > 1 LIMIT 1
            """)).first()
            if duplicates is None:
                connection.execute(text("""
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_manager_report_account_chat
                    ON manager_reports(account_id, chat_id)
                """))
        for table, columns in additions.items():
            if table not in table_names:
                continue
            existing = {item["name"] for item in inspector.get_columns(table)}
            for name, ddl in columns.items():
                if name not in existing:
                    connection.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {ddl}'))

            if table == "sync_state" and "last_success_at" not in existing:
                # Only old rows that explicitly recorded a successful cycle can seed this new field.
                connection.execute(text("""
                    UPDATE sync_state SET last_success_at = last_sync_at WHERE status = 'success'
                """))

        # v0.4.2 подставляла «Виден» при полном отсутствии явного статуса.
        # После добавления provenance такой legacy-результат нельзя выдавать за
        # подтверждение WB. Явные v0.5.0-статусы имеют status_raw и не затрагиваются.
        if "review_snapshots" in table_names:
            connection.execute(text("""
                UPDATE review_snapshots
                SET status = 'Статус не определён',
                    status_code = 'unknown',
                    status_source = 'history',
                    status_explicit = 0,
                    status_observed_at = NULL
                WHERE status = 'Виден'
                  AND (status_raw IS NULL OR status_raw = '')
                  AND COALESCE(status_explicit, 0) = 0
            """))
            snapshot_columns = {item["name"] for item in inspect(connection).get_columns("review_snapshots")}
            if "updated_at" in snapshot_columns:
                connection.execute(text("""
                    UPDATE review_snapshots
                    SET first_seen_at = COALESCE(first_seen_at, updated_at, CURRENT_TIMESTAMP),
                        last_seen_at = COALESCE(last_seen_at, updated_at, CURRENT_TIMESTAMP)
                    WHERE first_seen_at IS NULL OR last_seen_at IS NULL
                """))
            else:
                connection.execute(text("""
                    UPDATE review_snapshots
                    SET first_seen_at = COALESCE(first_seen_at, CURRENT_TIMESTAMP),
                        last_seen_at = COALESCE(last_seen_at, CURRENT_TIMESTAMP)
                    WHERE first_seen_at IS NULL OR last_seen_at IS NULL
                """))
        if "review_versions" in table_names:
            connection.execute(text("""
                UPDATE review_versions
                SET status = 'Статус не определён', source = 'history'
                WHERE status = 'Виден' AND (status_raw IS NULL OR status_raw = '')
            """))
        if "chats" in table_names:
            if {"order_snapshots", "review_snapshots"} <= table_names:
                connection.execute(text("""
                    UPDATE chats
                    SET review_status = 'Статус не определён'
                    WHERE review_status = 'Виден'
                      AND NOT EXISTS (
                        SELECT 1
                        FROM order_snapshots AS orders
                        JOIN review_snapshots AS reviews
                          ON reviews.account_id = chats.account_id
                         AND reviews.rid = orders.rid
                        WHERE orders.chat_id = chats.id
                          AND reviews.status_explicit = 1
                          AND reviews.status_code = 'visible'
                      )
                """))
            else:
                connection.execute(text("""
                    UPDATE chats SET review_status = 'Статус не определён'
                    WHERE review_status = 'Виден'
                """))
        from .chat_delta import DEPENDENCIES, install
        if {"accounts", "chats", *DEPENDENCIES} <= table_names:
            install(connection)

