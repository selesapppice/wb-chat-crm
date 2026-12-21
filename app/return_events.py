"""One WB sales-report return per cabinet and sale ID, independent of payouts."""
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlencode

from sqlalchemy import select

from .analytics_calendar import business_day
from .models import ReturnHistorySnapshot
from .review_f12 import review_raw


@dataclass(frozen=True)
class ReturnEvent:
    account_id: str
    rid: str
    nm_id: str | None
    sale_id: str
    day: date | None


def return_events(db, accounts):
    h = ReturnHistorySnapshot
    # The unique (account_id, sale_id) constraint also covers repeated syncs.
    rows = db.execute(select(h.account_id, h.rid, h.nm_id, h.sale_id, h.event_date, h.raw_json)
                      .where(h.account_id.in_(accounts)).order_by(h.event_date.desc().nulls_last(), h.id.desc()))
    for row in rows:
        if not row.sale_id.upper().startswith("R"):
            continue
        raw = review_raw(row.raw_json)
        stamp = raw.get("date") or raw.get("saleDate")
        # Older caches normalized naive WB times to UTC, or used lastChangeDate.
        # Preserve the original local day. A revision alone cannot date a return.
        if isinstance(stamp, str):
            day = business_day(stamp)
        elif not stamp and "lastChangeDate" in raw:
            day = None
        else:
            day = business_day(row.event_date)
        yield ReturnEvent(row.account_id, row.rid, row.nm_id, row.sale_id, day)


def history_href(account, sale_id):
    return "/workspace?" + urlencode(dict(section="analytics", account_id=account, panel="finance", sale_id=sale_id))
