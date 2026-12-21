"""Observed Seller product analytics. Each response keeps its own business period."""
import asyncio
import json
from datetime import date, datetime, timezone
from math import isfinite
from sqlalchemy import select
from .account_registry import expected_supplier_id
from .models import Account, Chat, SellerProductDetail, SellerProductMetricsHistory
from .seller_product_details import _article, _project, save_product_details

BASE = "https://seller-content.wildberries.ru/ns/analytics-api/content-analytics/api/"
METRIC_URLS = {"funnel": BASE+"v1/sales-funnel", "orderHistory": BASE+"v1/order-count",
               "priceHistory": BASE+"v2/price-history"}


def _day(value):
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError("seller_metrics_date")
    try:
        result = date.fromisoformat(value)
    except ValueError:
        raise ValueError("seller_metrics_date") from None
    if not 2000 <= result.year <= 2100:
        raise ValueError("seller_metrics_date")
    return result


def _number(value, *, integer=False):
    if type(value) not in ((int,) if integer else (int, float)) or not isfinite(value) or not 0 <= value < 2**53:
        raise ValueError("seller_metrics_number")
    return value


def normalise_metric(kind, payload):
    if not isinstance(payload, dict) or payload.get("error") is not False or not isinstance(payload.get("data"), dict):
        raise ValueError("seller_metrics_schema")
    data = payload["data"]
    if kind == "funnel":
        start, end = _day(data.get("start")), _day(data.get("end"))
        if end < start or (end-start).days > 365:
            raise ValueError("seller_metrics_period")
        result = {"start": start.isoformat(), "end": end.isoformat()}
        for key in ("openCardCount","addToCartCount","orderCount","buyoutCount"):
            result[key] = _number(data.get(key), integer=True)
        for key in ("addToCartPercent","orderPercent","buyoutPercent"):
            result[key] = _number(data.get(key))
        return result
    key, date_key, amount = ("orders", "dt", "count") if kind == "orderHistory" else ("prices", "dt", "price")
    if kind not in ("orderHistory", "priceHistory"):
        raise ValueError("seller_metrics_kind")
    rows = data.get(key)
    if not isinstance(rows, list) or len(rows) > 740:
        raise ValueError("seller_metrics_series")
    if kind == "priceHistory" and not rows:
        # WB's observed empty response uses zero amounts and sentinel dates.
        if (all(data.get(k) == 0 and type(data.get(k)) in (int,float) for k in ("minPrice","currentPrice","maxPrice"))
                and data.get("firstDt") == data.get("lastDt") == "0001-01-01"):
            return {"available": False}
        raise ValueError("seller_metrics_empty_prices")
    if not rows:
        raise ValueError("seller_metrics_empty_orders")
    points, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("seller_metrics_row")
        day = _day(row.get(date_key))
        if day in seen:
            raise ValueError("seller_metrics_duplicate_day")
        seen.add(day)
        value = _number(row.get(amount), integer=kind=="orderHistory")
        if kind=="priceHistory" and value == 0:
            raise ValueError("seller_metrics_zero_price")
        points.append({"dt": day.isoformat(), amount: value})
    points.sort(key=lambda r:r["dt"])
    if kind=="orderHistory":
        first, last = _day(points[0]["dt"]), _day(points[-1]["dt"])
        if (last-first).days + 1 != len(points):
            raise ValueError("seller_metrics_daily_gap")
        return {"start":first.isoformat(), "end":last.isoformat(), "orders":points}
    first, last = _day(data.get("firstDt")), _day(data.get("lastDt"))
    if first > last or not all(first <= _day(p["dt"]) <= last for p in points):
        raise ValueError("seller_metrics_price_period")
    values = {k:_number(data.get(k)) for k in ("minPrice","currentPrice","maxPrice")}
    if not 0 < values["minPrice"] <= values["maxPrice"] or values["currentPrice"] <= 0:
        raise ValueError("seller_metrics_price_range")
    # RUB is verified from the Seller UI's buyout-price range, not guessed per buyer order.
    return {"available":True, "currency":"RUB", "firstDt":first.isoformat(), "lastDt":last.isoformat(),
            **values, "prices":points}


def archive_metric_snapshot(db, snapshot):
    if snapshot.kind != "metrics":
        raise ValueError("seller_metrics_archive_kind")
    facts = _project("metrics", json.loads(snapshot.facts_json), snapshot.nm_id)
    if not facts:
        raise ValueError("seller_metrics_archive_schema")
    funnel = normalise_metric("funnel", {"error":False, "data":facts.get("funnel")})
    key = (snapshot.account_id, snapshot.nm_id, _day(funnel["start"]), _day(funnel["end"]))
    stamp = snapshot.observed_at
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    row = db.get(SellerProductMetricsHistory, key)
    if row is not None:
        prior = row.observed_at
        if prior.tzinfo is None:
            prior = prior.replace(tzinfo=timezone.utc)
        if prior >= stamp:
            return False
    else:
        row = SellerProductMetricsHistory(account_id=key[0], nm_id=key[1], period_start=key[2], period_end=key[3])
        db.add(row)
    row.observed_at = stamp
    row.facts_json = json.dumps(facts, ensure_ascii=False, allow_nan=False)
    return True


async def sync_product_metrics(context, headers, verify, supplier_id, sessions, *, pause=1.5):
    account = "zhelezoglo"
    with sessions() as db:
        profile = db.get(Account, account)
        if not profile or not profile.enabled or not supplier_id or expected_supplier_id(db, account)!=supplier_id:
            raise ValueError("seller_product_account_mismatch")
        wanted = {_article(n) for n in db.scalars(select(Chat.article).where(
            Chat.account_id==account, Chat.is_demo.is_(False)).distinct())} - {None}
        rows = db.scalars(select(SellerProductDetail).where(
            SellerProductDetail.account_id==account, SellerProductDetail.kind=="catalog")).all()
        eligible = set()
        for row in rows:
            try:
                facts = json.loads(row.facts_json)
                if row.nm_id in wanted and str(facts.get("nmID"))==row.nm_id and not facts.get("inBasket"):
                    eligible.add(row.nm_id)
            except (TypeError, ValueError):
                continue
    saved, attempted = 0, 0
    for nm in sorted(eligible, key=int):
        facts = {"nmID":int(nm)}
        for kind, url in METRIC_URLS.items():
            if attempted:
                await asyncio.sleep(pause)
            if not await verify():
                raise ValueError("supplier_changed")
            attempted += 1
            response = await context.request.get(url, params={"nm_id":nm}, headers=headers,
                                                max_redirects=0, timeout=30000)
            try:
                if not response.ok:
                    raise RuntimeError(f"seller_http_{response.status}")
                content = await response.body()
                if len(content)>2_000_000:
                    raise ValueError("seller_metrics_size")
                payload = json.loads(content)
                data = payload.get("data") if isinstance(payload, dict) else None
                if isinstance(data, dict) and any(str(data[key]) != nm for key in ("nmID","nmId","nm_id") if key in data):
                    raise ValueError("seller_metrics_article")
                facts[kind] = normalise_metric(kind, payload)
            finally:
                await response.dispose()
            if not await verify():
                raise ValueError("supplier_changed")
        with sessions() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            saved += save_product_details(db, account, supplier_id, wanted, "metrics", [facts], datetime.now(timezone.utc))
            archive_metric_snapshot(db, db.get(SellerProductDetail, (account, nm, "metrics")))
            db.commit()
        print("seller_product_metrics", saved, "of", len(eligible), flush=True)
    return saved
