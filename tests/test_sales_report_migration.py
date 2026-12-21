from sqlalchemy import create_engine, event, inspect, select
from sqlalchemy.orm import Session
import pytest

from app.models import Account, SalesReportOperation
from app.sales_report_migration import migrate_sales_report_key


def legacy(engine):
    with engine.begin() as db:
        Account.__table__.create(db)
        db.execute(Account.__table__.insert().values(id='pilot', name='Pilot', token_env='TEST'))
        db.exec_driver_sql('''CREATE TABLE sales_report_operations (
            account_id VARCHAR(40) NOT NULL REFERENCES accounts(id), rrd_id VARCHAR(32) NOT NULL,
            rid VARCHAR(180) NOT NULL, nm_id VARCHAR(80) NOT NULL, operation VARCHAR(10) NOT NULL,
            order_date DATE, event_date DATE, amount VARCHAR(32), currency VARCHAR(3),
            warehouse VARCHAR(180), title VARCHAR(500), vendor_code VARCHAR(180), brand VARCHAR(180),
            subject VARCHAR(180), observed_at DATETIME NOT NULL, PRIMARY KEY(account_id,rrd_id))''')
        db.exec_driver_sql('''INSERT INTO sales_report_operations VALUES
            ('pilot','999','order','123','return','2026-01-02','2026-02-02','1250.25','RUB',
             'Warehouse','Product','sku','Brand','Category','2026-12-07 10:00:00')''')


def test_legacy_migration_is_lossless_idempotent_and_allows_report_row_keys(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    try:
        legacy(engine)
        migrate_sales_report_key(engine)
        migrate_sales_report_key(engine)
        with Session(engine) as db:
            row = db.get(SalesReportOperation, ("pilot", "", "999"))
            assert row.amount == "1250.25" and row.vendor_code == "sku" and row.warehouse == "Warehouse"
            assert row.order_date.isoformat() == "2026-01-02" and row.title == "Product"
            for report in ("1", "2"):
                db.add(SalesReportOperation(account_id="pilot", report_id=report, rrd_id="999",
                    rid="order", nm_id="123", operation="return"))
            db.commit()
            assert len(db.scalars(select(SalesReportOperation)).all()) == 3
        with engine.connect() as db:
            assert db.exec_driver_sql('PRAGMA integrity_check').scalar_one() == 'ok'
            assert db.exec_driver_sql('PRAGMA foreign_key_check').fetchall() == []
    finally:
        engine.dispose()


def test_failed_migration_rolls_back_original_table(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'failure.db'}")
    try:
        legacy(engine)
        def fail(connection, cursor, statement, parameters, context, many):
            if statement.startswith('ALTER TABLE sales_report_operations_report_key'):
                raise RuntimeError('test interruption')
        event.listen(engine, 'before_cursor_execute', fail)
        with pytest.raises(RuntimeError, match='test interruption'):
            migrate_sales_report_key(engine)
        event.remove(engine, 'before_cursor_execute', fail)
        assert 'report_id' not in {row['name'] for row in inspect(engine).get_columns('sales_report_operations')}
        with engine.connect() as db:
            assert db.exec_driver_sql('SELECT amount FROM sales_report_operations').scalar_one() == '1250.25'
        migrate_sales_report_key(engine)
    finally:
        engine.dispose()
