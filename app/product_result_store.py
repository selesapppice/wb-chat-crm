"""Daily product figures beside the CRM SQLite file, never in the CRM schema."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path

from sqlalchemy import select

from .analytics_calendar import MOSCOW, business_day, in_period
from .models import ItemRatingSnapshot
from .product_result_api import _nm, _number


_FIELDS = frozenset({"public_rating", "public_count", "wb_rating", "wb_count", "wb_stock", "seller_stock"})
_SCHEMA = """
CREATE TABLE IF NOT EXISTS product_daily (
    account_id TEXT NOT NULL, nm_id TEXT NOT NULL, metric TEXT NOT NULL,
    moscow_day TEXT NOT NULL, observed_at TEXT NOT NULL, value NUMERIC NOT NULL,
    PRIMARY KEY (account_id, nm_id, metric, moscow_day)
) WITHOUT ROWID
"""
_WRITE = """
INSERT INTO product_daily (account_id, nm_id, metric, moscow_day, observed_at, value)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT (account_id, nm_id, metric, moscow_day) DO UPDATE SET
    observed_at = excluded.observed_at, value = excluded.value
WHERE excluded.observed_at > product_daily.observed_at
"""


def cache_path(db) -> Path | None:
    url = db.get_bind().engine.url
    if (url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:"
            or url.database.startswith("file:") or url.query.get("mode") == "memory"):
        return None
    path = Path(url.database).resolve()
    return path.with_name(path.name + ".product-results.sqlite3")


def save_metrics(db, account_id, rows, observed_at) -> int:
    """Store only supplied cells, returning the number written. No CRM transaction changes."""
    path = cache_path(db)
    if path is None or not rows:
        return 0
    if not isinstance(account_id, str) or not account_id.strip() or len(account_id) > 40 or account_id == "all":
        raise ValueError("invalid_product_account")
    if not isinstance(observed_at, datetime) or observed_at.utcoffset() is None:
        raise ValueError("missing_observation_timezone")
    stamp = observed_at.astimezone(timezone.utc).isoformat(timespec="microseconds")
    day = observed_at.astimezone(MOSCOW).date().isoformat()
    cells = []
    for nm, fields in rows.items():
        article = _nm(nm)
        if not isinstance(fields, dict) or fields.keys() - _FIELDS:
            raise ValueError("invalid_product_fields")
        for field, value in fields.items():
            if value is not None:
                cells.append((account_id, article, field, day, stamp, _number(value, field)))
    if not cells:
        return 0
    with closing(sqlite3.connect(path)) as con, con:
        con.execute(_SCHEMA)
        return con.executemany(_WRITE, cells).rowcount


def _cached(path, accounts, articles, window):
    if path is None or not path.is_file():
        return []
    # SQLite's single MAX picks companion columns from the same row. The key
    # guarantees only one row for that metric on any given Moscow day.
    sql = f"""SELECT account_id, nm_id, metric, value, MAX(observed_at)
              FROM product_daily WHERE account_id IN ({','.join('?' for _ in accounts)})"""
    params = list(accounts)
    if articles:
        sql += f" AND nm_id IN ({','.join('?' for _ in articles)})"
        params.extend(articles)
    if window.start:
        sql += " AND moscow_day >= ?"
        params.append(window.start.isoformat())
    if window.end:
        sql += " AND moscow_day <= ?"
        params.append(window.end.isoformat())
    sql += " GROUP BY account_id, nm_id, metric"
    try:
        # A page view never creates a file or waits for a lengthy writer.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as con:
            return con.execute(sql, params).fetchall()
    except sqlite3.Error:
        logging.getLogger(__name__).warning("Product result cache unavailable")
        return []


def _annual(start, end):
    try:
        return (date.fromisoformat(end) - date.fromisoformat(start)).days == 364
    except (TypeError, ValueError):
        return False


def attach_metrics(db, items, window):
    """Enrich only already selected cabinet/article pairs. Each column has its own clock."""
    if not items:
        return
    selected = {(row["account_id"], row["nm_id"]): {} for row in items}
    accounts = sorted({key[0] for key in selected})
    # Limit bind parameters for older SQLite versions. Always recheck the full pair.
    articles = sorted({key[1] for key in selected}) if len(selected) <= 500 else []

    def observe(account_id, nm, field, value, stamp):
        cells = selected.get((account_id, nm))
        if cells is None or field not in _FIELDS or value is None:
            return
        try:
            if isinstance(stamp, str):
                stamp = datetime.fromisoformat(stamp)
            if not isinstance(stamp, datetime):
                return
            stamp = stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)
            if not in_period(business_day(stamp), window.start, window.end):
                return
            if field not in cells or stamp > cells[field][0]:
                cells[field] = (stamp, _number(value, field))
        except (ValueError, OverflowError):
            return

    for cached in _cached(cache_path(db), accounts, articles, window):
        observe(*cached)

    r = ItemRatingSnapshot
    query = select(r.account_id, r.nm_id, r.feedback_rating, r.feedback_count, r.observed_at,
                   r.period_start, r.period_end).where(r.account_id.in_(accounts))
    if articles:
        query = query.where(r.nm_id.in_(articles))
    for row in db.execute(query):
        if _annual(row.period_start, row.period_end):
            observe(row.account_id, row.nm_id, "wb_rating", row.feedback_rating, row.observed_at)
            observe(row.account_id, row.nm_id, "wb_count", row.feedback_count, row.observed_at)

    for row in items:
        cells = selected[row["account_id"], row["nm_id"]]
        metrics = {field: value for field, (_, value) in cells.items()}
        stamps = [stamp for stamp, _ in cells.values()]
        if row["full"]:
            stamps.append(datetime.fromisoformat(row["full"]["observed_at"]))
        if stamps:
            metrics["updated_at"] = max(stamps).astimezone(timezone.utc).isoformat()
        row["metrics"] = metrics
