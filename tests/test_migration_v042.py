from sqlalchemy import create_engine, inspect, text

from app.database import migrate_sqlite_schema


def test_official_order_currency_column_preserves_existing_rows(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'orders.db'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE official_order_feed_snapshots (id INTEGER PRIMARY KEY, account_id VARCHAR(80), srid VARCHAR(180), seller_price FLOAT)"))
        connection.execute(text("INSERT INTO official_order_feed_snapshots VALUES (1, 'zhelezoglo', 'order-1', 1500)"))
    migrate_sqlite_schema(engine)
    migrate_sqlite_schema(engine)
    assert "currency" in {column["name"] for column in inspect(engine).get_columns("official_order_feed_snapshots")}
    with engine.connect() as connection:
        assert connection.execute(text("SELECT srid, seller_price, currency FROM official_order_feed_snapshots WHERE id=1")).one() == ("order-1", 1500, None)


def test_report_unique_index_keeps_existing_duplicates_untouched(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'reports.db'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE manager_reports (id INTEGER PRIMARY KEY, account_id VARCHAR(80), chat_id INTEGER)"))
        connection.execute(text("INSERT INTO manager_reports VALUES (1, 'zhelezoglo', 7), (2, 'zhelezoglo', 7)"))
    migrate_sqlite_schema(engine)
    with engine.connect() as connection:
        assert connection.execute(text("SELECT COUNT(*) FROM manager_reports")).scalar_one() == 2
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM manager_reports WHERE id=2"))
    migrate_sqlite_schema(engine)
    assert any(index["name"] == "uq_manager_report_account_chat" for index in inspect(engine).get_indexes("manager_reports"))


def test_v042_review_tables_are_extended_without_losing_rows(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE review_snapshots (id INTEGER PRIMARY KEY, account_id VARCHAR(80), feedback_id VARCHAR(180), rid VARCHAR(180), status VARCHAR(100))"))
        connection.execute(text("CREATE TABLE review_versions (id INTEGER PRIMARY KEY, review_id INTEGER, content_hash VARCHAR(64), status VARCHAR(100))"))
        connection.execute(text("CREATE TABLE internal_wb_observations (id INTEGER PRIMARY KEY, account_id VARCHAR(80), response_json TEXT)"))
        connection.execute(text("INSERT INTO internal_wb_observations VALUES (1,'pobeda','{}')"))
        connection.execute(text("CREATE TABLE chats (id INTEGER PRIMARY KEY, account_id VARCHAR(80), review_status VARCHAR(100))"))
        connection.execute(text("CREATE TABLE order_snapshots (id INTEGER PRIMARY KEY, account_id VARCHAR(80), chat_id INTEGER, rid VARCHAR(180))"))
        connection.execute(text("INSERT INTO chats(id,account_id,review_status) VALUES (1,'pobeda','Виден')"))
        connection.execute(text("INSERT INTO order_snapshots(id,account_id,chat_id,rid) VALUES (1,'pobeda',1,'rid-1')"))
        connection.execute(text("INSERT INTO review_snapshots(id,account_id,feedback_id,rid,status) VALUES (1,'pobeda','f1','rid-1','Виден')"))
        connection.execute(text("INSERT INTO review_versions(id,review_id,content_hash,status) VALUES (1,1,'hash','Виден')"))
    migrate_sqlite_schema(engine)
    migrate_sqlite_schema(engine)
    columns = {item["name"] for item in inspect(engine).get_columns("review_snapshots")}
    assert {"status_code", "status_raw", "status_source", "status_explicit", "first_seen_at", "last_seen_at"} <= columns
    observation_columns = {item["name"] for item in inspect(engine).get_columns("internal_wb_observations")}
    assert {"request_json", "last_observed_at"} <= observation_columns
    with engine.connect() as connection:
        assert connection.execute(text("SELECT last_observed_at FROM internal_wb_observations WHERE id=1")).scalar_one() is None
        assert connection.execute(text("SELECT feedback_id FROM review_snapshots WHERE id=1")).scalar_one() == "f1"
        snapshot = connection.execute(text(
            "SELECT status,status_code,status_source,status_explicit,first_seen_at,last_seen_at "
            "FROM review_snapshots WHERE id=1"
        )).one()
        assert snapshot[:4] == ("Статус не определён", "unknown", "history", 0)
        assert snapshot.first_seen_at is not None and snapshot.last_seen_at is not None
        assert connection.execute(text("SELECT status FROM review_versions WHERE id=1")).scalar_one() == "Статус не определён"
        assert connection.execute(text("SELECT review_status FROM chats WHERE id=1")).scalar_one() == "Статус не определён"

    # Повторный запуск не должен понизить уже доказанный v0.5.0 visible.
    with engine.begin() as connection:
        connection.execute(text("""
            UPDATE review_snapshots
            SET status='Виден', status_code='visible', status_raw='isHidden=false',
                status_source='internal', status_explicit=1
            WHERE id=1
        """))
        connection.execute(text("UPDATE chats SET review_status='Виден' WHERE id=1"))
    migrate_sqlite_schema(engine)
    with engine.connect() as connection:
        assert connection.execute(text("SELECT status FROM review_snapshots WHERE id=1")).scalar_one() == "Виден"
        assert connection.execute(text("SELECT review_status FROM chats WHERE id=1")).scalar_one() == "Виден"
