"""Preserve pre-reportId rows while replacing SQLite's financial primary key."""
from sqlalchemy import inspect
from sqlalchemy.schema import CreateTable


def migrate_sales_report_key(engine):
    from .models import SalesReportOperation
    table = SalesReportOperation.__table__
    with engine.begin() as connection:
        inspector = inspect(connection)
        if table.name not in inspector.get_table_names():
            return
        columns = {column["name"] for column in inspector.get_columns(table.name)}
        if "report_id" in columns:
            return
        # A savepoint makes DDL transactional even with sqlite3 legacy mode.
        connection.exec_driver_sql("SAVEPOINT migrate_sales_report_key")
        try:
            ddl = str(CreateTable(table).compile(dialect=engine.dialect))
            ddl = ddl.replace("CREATE TABLE sales_report_operations", "CREATE TABLE sales_report_operations_report_key", 1)
            connection.exec_driver_sql(ddl)
            names = [column.name for column in table.columns if column.name != "report_id"]
            quoted = ", ".join('"' + name + '"' for name in names)
            connection.exec_driver_sql(f"INSERT INTO sales_report_operations_report_key ({quoted}, report_id) "  # nosec B608 - identifiers are module constants or quoted, values are bound
                                       f"SELECT {quoted}, '' FROM sales_report_operations")
            before = connection.exec_driver_sql("SELECT count(*) FROM sales_report_operations").scalar_one()
            after = connection.exec_driver_sql("SELECT count(*) FROM sales_report_operations_report_key").scalar_one()
            if before != after:
                raise ValueError("sales_report_migration_count_mismatch")
            connection.exec_driver_sql("DROP TABLE sales_report_operations")
            connection.exec_driver_sql("ALTER TABLE sales_report_operations_report_key RENAME TO sales_report_operations")
            for index in table.indexes:
                index.create(connection, checkfirst=True)
            connection.exec_driver_sql("RELEASE SAVEPOINT migrate_sales_report_key")
        except Exception:
            connection.exec_driver_sql("ROLLBACK TO SAVEPOINT migrate_sales_report_key")
            connection.exec_driver_sql("RELEASE SAVEPOINT migrate_sales_report_key")
            raise
