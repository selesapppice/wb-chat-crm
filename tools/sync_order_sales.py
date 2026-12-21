"""Manual read-only WB import. Run from the CRM directory with python -m tools.sync_order_sales."""

from __future__ import annotations

import argparse
import json
import sys
import time
from email.utils import parsedate_to_datetime
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
from sqlalchemy import and_, or_
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import make_url

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings
from app.finance_sales_schedule import ACCOUNT, permitted, pilot_database, writes_disabled


URL = "https://finance-api.wildberries.ru/api/finance/v1/sales-reports/detailed"
FIELDS = ("reportId rrdId nmId srid orderDt saleDt docTypeName sellerOperName quantity retailAmount currency "
          "retailPriceWithDisc spp officeName vendorCode subjectName brandName title").split()
INTERVAL = 62
LIMIT = 100_000


def _now():
    return datetime.now(timezone.utc)


def _local(settings):
    return (settings.host in {"localhost", "127.0.0.1", "::1"}
            and writes_disabled(settings)
            and pilot_database(settings) is not None)


def _reserve(db):
    """A separate invocation cannot bypass the interval or race another importer."""
    from app.models import SyncState

    now = _now()
    stmt = insert(SyncState).values(account_id=ACCOUNT, source="finance_sales_manual",
                                    status="manual", last_sync_at=now)
    result = db.execute(stmt.on_conflict_do_update(
        index_elements=["account_id", "source"], set_={"last_sync_at": now, "cursor": None},
        where=and_(SyncState.last_sync_at <= now - timedelta(seconds=INTERVAL),
                   or_(SyncState.cursor.is_(None), SyncState.cursor <= now.isoformat())),
    ))
    db.commit()
    return result.rowcount == 1


def _rate_limit(db, response):
    """Persist the provider's pause for both CLI and scheduled imports."""
    from app.models import SyncState
    now = _now()
    headers = getattr(response, "headers", {})
    value = str(headers.get("X-Ratelimit-Retry") or headers.get("Retry-After", "")).strip()
    seconds = 3600
    try:
        if value.isascii() and value.isdecimal():
            seconds = int(value)
        elif value:
            stamp = parsedate_to_datetime(value)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            seconds = max(0, int((stamp - now).total_seconds()) + 1)
        until = now + timedelta(seconds=max(INTERVAL, seconds))
    except (ValueError, TypeError, OverflowError):
        until = now + timedelta(hours=1)
    state = db.query(SyncState).filter_by(account_id=ACCOUNT, source="finance_sales_manual").one()
    state.cursor = until.isoformat()
    state.status = "backoff"
    state.last_error = "wb_rate_limited"
    db.commit()
    return until.isoformat()


def _cursor(value):
    text = str(value)
    if (type(value) not in (str, int) or not text.isascii() or not text.isdecimal()
            or len(text) > 20 or int(text) <= 0):
        raise ValueError("invalid_cursor")
    return int(text)


def sync(date_from: str, date_to: str, rrd_id: int = 0, max_pages: int = 3, *, scheduled: bool = False):
    result = {"pages": 0, "rows": 0, "added": 0, "updated": 0, "conflicts": 0, "next_rrd_id": 0}
    try:
        start, end = date.fromisoformat(date_from), date.fromisoformat(date_to)
        if (start.isoformat() != date_from or end.isoformat() != date_to or end < start
                or type(max_pages) is not int or max_pages < 1
                or type(rrd_id) is not int or rrd_id < 0 or len(str(rrd_id)) > 20):
            raise ValueError("period")
    except (TypeError, ValueError):
        return dict(result, status="invalid_parameters")
    result["next_rrd_id"] = rrd_id
    try:
        settings = get_settings()
        if scheduled:
            if not permitted(settings):
                return dict(result, status="finance_schedule_disabled")
        elif not _local(settings):
            return dict(result, status="local_read_only_pilot_required")
        from app.account_registry import expected_supplier_id, official_supplier_id, pilot_reader_scope
        from app.wb_token_identity import check_account_binding
        from app.database import SessionLocal
        from app.models import Account
        from app.wb_rate_limits import wb_quota_tier
        from app.wb_token_identity import TokenIdentityError
        from app.sales_report import save_sales_page
        from app.services import account_token

        with SessionLocal() as db:
            if db.get_bind().url != make_url(settings.database_url):
                return dict(result, status="database_mismatch")
            if scheduled and not pilot_reader_scope(db, settings.active_account_ids):
                return dict(result, status="account_disabled")
            account = db.get(Account, ACCOUNT)
            supplier = expected_supplier_id(db, ACCOUNT)
            if not account or not account.enabled or not supplier or official_supplier_id(db, ACCOUNT) != supplier:
                return dict(result, status="inactive_or_unbound")
            token = account_token(settings, ACCOUNT)
            try:
                bound = bool(token) and check_account_binding(token, supplier)
            except TokenIdentityError:
                bound = False
            if not bound:
                return dict(result, status="unconfirmed_token")
            tier = wb_quota_tier(token)
            if tier == "test":
                return dict(result, status="test_token_rejected")
            if tier not in {"personal", "service"}:
                return dict(result, status="unconfirmed_token_quota")
            db.rollback()
            with httpx.Client(trust_env=False, follow_redirects=False, timeout=120.0) as client:
                for page in range(max_pages):
                    if page:
                        time.sleep(INTERVAL)
                    if not _reserve(db):
                        return dict(result, status="cooldown_62_seconds")
                    body = {"dateFrom": date_from, "dateTo": date_to, "period": "weekly",
                            "limit": LIMIT, "rrdId": result["next_rrd_id"], "fields": FIELDS}
                    response = client.post(URL, headers={"Authorization": token}, json=body)
                    if response.status_code == 204:
                        return dict(result, status="complete", next_rrd_id=None)
                    if response.status_code == 429:
                        return dict(result, status="wb_rate_limited", retry_at=_rate_limit(db, response))
                    if response.status_code != 200:
                        return dict(result, status="wb_error", http_status=int(response.status_code))
                    payload = response.json()
                    rows = payload.get("data") if isinstance(payload, dict) else payload
                    if not isinstance(rows, list) or not rows or len(rows) > LIMIT:
                        return dict(result, status="unexpected_page")
                    try:
                        for row in rows:
                            _cursor(row["reportId"])
                    except (KeyError, TypeError, ValueError):
                        return dict(result, status="invalid_report_identity")
                    next_id = _cursor(rows[-1]["rrdId"])
                    if any(not result["next_rrd_id"] < _cursor(row["rrdId"]) <= next_id for row in rows):
                        return dict(result, status="invalid_cursor")
                    db.expire_all()
                    if (not db.get(Account, ACCOUNT).enabled or expected_supplier_id(db, ACCOUNT) != supplier
                            or official_supplier_id(db, ACCOUNT) != supplier or account_token(settings, ACCOUNT) != token
                            or (scheduled and not pilot_reader_scope(db, settings.active_account_ids))):
                        return dict(result, status="binding_changed")
                    stats = save_sales_page(db, ACCOUNT, supplier, rows, _now())
                    added = int(stats["added"])
                    db.commit()
                    result.update(pages=result["pages"] + 1, rows=result["rows"] + len(rows),
                                  added=result["added"] + added,
                                  updated=result["updated"] + int(stats.get("updated", 0)),
                                  conflicts=result["conflicts"] + int(stats.get("conflicts", 0)), next_rrd_id=next_id)
                    del rows, payload, response
        return dict(result, status="page_limit")
    except Exception:
        # Provider errors and DB exceptions can contain headers, IDs or entire rows.
        return dict(result, status="import_failed")


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Проверьте даты, номер продолжения и количество страниц. См. --help.\n")


def main(argv=None):
    parser = _Parser(description="Получить детализацию отчёта WB по Железогло за указанный период.")
    parser.add_argument("--date-from", required=True, metavar="YYYY-MM-DD")
    parser.add_argument("--date-to", required=True, metavar="YYYY-MM-DD")
    parser.add_argument("--rrd-id", type=int, default=0, help="Номер продолжения из next_rrd_id")
    parser.add_argument("--max-pages", type=int, default=3)
    result = sync(**vars(parser.parse_args(argv)))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in {"complete", "page_limit"} else 1


if __name__ == "__main__":
    sys.exit(main())
