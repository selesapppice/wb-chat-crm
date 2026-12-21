"""One verified Seller review-distribution snapshot per cabinet and product."""
from datetime import date, datetime, timezone
import json
import re

from sqlalchemy import select

from .account_registry import expected_supplier_id
from .models import Account, Chat, SellerProductFeedbackReport as Report
from .order_feed_adapter import safe_product_photo


_STARS = ("oneStar", "twoStar", "threeStar", "fourStar", "fiveStar")
_COUNTERS = ("disqualified", "blocked", "frozen")


def _article(value):
    if type(value) in (str, int) and re.fullmatch(r"[1-9][0-9]{0,18}", str(value)):
        return str(value)
    return None


def _label(value, limit=180):
    if isinstance(value, str) and 0 < len(value.strip()) <= limit and value.isprintable():
        if not re.search(r"[<>]|://|(?:authorization|cookie|token)\s*[:=]|\bbearer\s", value, re.I):
            return value.strip()
    return None


def _current(value):
    return value.get("current") if isinstance(value, dict) else None


def _count(value):
    return type(value) is int and 0 <= value < 2**53


def _facts(row):
    """Whitelist the stored and returned shape. Missing optional values stay unknown."""
    if not isinstance(row, dict):
        return None
    count, stars, rating = row.get("feedback_count"), row.get("stars"), row.get("feedback_rating")
    if (not _count(count) or not isinstance(stars, list) or len(stars) != 5
            or not all(map(_count, stars)) or sum(stars) != count):
        return None
    if rating is not None and (type(rating) not in (int, float) or not 0 <= rating <= 5):
        return None
    if any(row.get(key) is not None and not _count(row[key]) for key in _COUNTERS):
        return None
    shadow = row.get("is_shadowed")
    if shadow is not None and type(shadow) is not bool:
        return None
    return dict(feedback_count=count, feedback_rating=rating, stars=stars, is_shadowed=shadow,
                title=_label(row.get("title"), 500), brand=_label(row.get("brand")),
                subject=_label(row.get("subject")), vendor_code=_label(row.get("vendor_code")),
                main_photo=safe_product_photo(row.get("main_photo")),
                **{key: row.get(key) for key in _COUNTERS})


def _project(item):
    return _facts(dict(feedback_count=_current(item.get("feedbackCount")),
                       feedback_rating=_current(item.get("feedbackRating")),
                       stars=[_current(item.get(key)) for key in _STARS],
                       is_shadowed=item.get("isShadowed"), title=item.get("name"),
                       brand=item.get("brandName"), subject=item.get("subjectName"),
                       vendor_code=item.get("vendorCode"), main_photo=item.get("mainPhoto"),
                       **{key: item.get(key) for key in _COUNTERS}))


def _groups(payload):
    if not isinstance(payload, dict):
        return []
    result = payload.get("result")
    candidates = (payload, payload.get("data"), result.get("data") if isinstance(result, dict) else None)
    groups = [obj["distributionGroups"] for obj in candidates
              if isinstance(obj, dict) and "distributionGroups" in obj]
    return groups[0] if len(groups) == 1 and isinstance(groups[0], list) else []


def _stored(report):
    try:
        return _facts(json.loads(report.facts_json))
    except (ValueError, TypeError, RecursionError):
        return None


def _utc(value):
    # SQLite returns naive datetimes for timestamps persisted in UTC.
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def save_product_feedback(db, account_id, supplier_id, nm_ids, period_from, period_to, payload, observed_at):
    """Save vetted rows only. The caller owns the transaction."""
    account = db.get(Account, account_id)
    if not account or not account.enabled or not supplier_id or expected_supplier_id(db, account_id) != supplier_id:
        raise ValueError("product_feedback_account_mismatch")
    if type(period_from) is not date or type(period_to) is not date or period_from > period_to:
        raise ValueError("product_feedback_period")
    if not isinstance(observed_at, datetime) or observed_at.utcoffset() is None:
        raise ValueError("product_feedback_timestamp")
    stamp = _utc(observed_at)
    if isinstance(nm_ids, (str, bytes)) or not nm_ids:
        return 0
    wanted = {_article(nm) for nm in nm_ids} - {None}
    rows, conflicts = {}, set()
    for group in _groups(payload):
        items = group.get("items") if isinstance(group, dict) else None
        if not isinstance(items, list):
            continue
        for item in items:
            nm = _article(item.get("nmId")) if isinstance(item, dict) else None
            if nm not in wanted:
                continue
            facts = _project(item)
            if facts is None or (nm in rows and rows[nm] != facts):
                conflicts.add(nm)
                continue
            rows[nm] = facts
    keys = sorted(rows.keys() - conflicts)
    saved = 0
    for start in range(0, len(keys), 500):
        eligible = select(Chat.article).where(Chat.account_id == account_id, Chat.is_demo.is_(False),
                                              Chat.article.in_(keys[start:start + 500])).distinct()
        for nm in db.scalars(eligible):
            report = db.get(Report, (account_id, nm))
            facts = rows[nm]
            if report is None:
                report = Report(account_id=account_id, nm_id=nm)
                db.add(report)
            else:
                if _utc(report.observed_at) >= stamp:
                    continue
                previous = _stored(report)
                # A sparse reply must not erase known values or mix two reporting periods.
                if previous and any(value is not None and facts[key] is None for key, value in previous.items()):
                    continue
            report.period_from, report.period_to, report.observed_at = period_from, period_to, stamp
            report.facts_json = json.dumps(facts, ensure_ascii=False, allow_nan=False)
            saved += 1
    if saved:
        db.flush()
    return saved


def product_feedback_for(db, account_id, nm_id):
    nm = _article(nm_id)
    if not nm:
        return None
    report = db.get(Report, (account_id, nm))
    facts = _stored(report) if report else None
    if not facts:
        return None
    return dict(nm_id=nm, period_from=report.period_from.isoformat(), period_to=report.period_to.isoformat(),
                observed_at=_utc(report.observed_at).isoformat(), **facts)


REPORT_URL = "https://seller-content.wildberries.ru/ns/analytics-api/content-analytics/api/v2/product-feedbacks/report"


async def sync_product_feedback(context, headers, verify, supplier_id, sessions, *, pause=2):
    """One report per five known articles. Never run when a drawer opens."""
    import asyncio
    from datetime import timedelta
    from .analytics_calendar import MOSCOW
    account = "zhelezoglo"
    with sessions() as db:
        if not supplier_id or expected_supplier_id(db, account) != supplier_id or not db.get(Account, account).enabled:
            raise ValueError("product_feedback_account_mismatch")
        ids = sorted({nm for nm in db.scalars(select(Chat.article).where(
            Chat.account_id == account, Chat.is_demo.is_(False)).distinct()) if _article(nm)})
    end = datetime.now(MOSCOW).date() - timedelta(days=1)
    start = end - timedelta(days=363)
    saved = 0
    print("product_articles", len(ids), flush=True)
    for slot in range(0, len(ids), 5):
        batch = ids[slot:slot+5]
        if slot:
            await asyncio.sleep(pause)
        if not await verify():
            raise ValueError("supplier_changed")
        ordering = {"field": "feedbackRating", "mode": "desc"}
        query = {"currentPeriod": {"start": start.isoformat(), "end": end.isoformat()},
                 "nmIds": [int(n) for n in batch], "subjectIds": [], "brandNames": [], "tagIds": [],
                 "isNotIncludeNMsWithoutSales": False, "distributionOrderBy": ordering,
                 "mainMetricsOrderBy": ordering, "includeShadowedNMs": False, "includeFeedbacksForPointsBadge": False}
        resp = await context.request.post(REPORT_URL, headers=headers, data=query, timeout=30000, max_redirects=0)
        try:
            if not resp.ok:
                raise RuntimeError(f"seller_http_{resp.status}")
            payload = await resp.json()
            if not _groups(payload) and not any(isinstance(o, dict) and o.get("distributionGroups") == []
                                               for o in (payload, payload.get("data") if isinstance(payload, dict) else {})):
                raise ValueError("product_feedback_unknown_schema")
        finally:
            await resp.dispose()
        if not await verify():
            raise ValueError("supplier_changed")
        with sessions() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            saved += save_product_feedback(db, account, supplier_id, batch, start, end, payload, datetime.now(timezone.utc))
            db.commit()
        print("product_checked", slot+len(batch), "saved", saved, flush=True)
    return saved

