"""Daily Seller counts deduplicated across overlapping saved observations.

These aggregates never participate in CRM order/return totals or finance.
"""
import json
from datetime import date, datetime, timezone
from sqlalchemy import case, func, select, union_all
from .analytics_calendar import business_day
from .models import SellerProductDetail, SellerProductMetricsHistory
from .seller_product_metrics import normalise_metric


def daily_orders_summary(db, products, *, start=None, end=None):
    if not products:
        return {"rows": [], "by_day": [], "invalid_records": 0}
    accounts = sorted({key[0] for key in products})
    queries = []
    for model in (SellerProductDetail, SellerProductMetricsHistory):
        # Project only the small daily series, not descriptions and price histories.
        safe = case((func.json_valid(model.facts_json) == 1, model.facts_json), else_="{}")
        query = select(model.account_id, model.nm_id, model.observed_at,
                       func.json_extract(safe, "$.nmID"),
                       func.json_extract(safe, "$.orderHistory")).where(model.account_id.in_(accounts))
        if model is SellerProductDetail:
            query = query.where(model.kind == "metrics")
        queries.append(query)
    points, invalid = {}, set()
    for account, nm, observed, source_nm, raw in db.execute(union_all(*queries)):
        key = (account, nm)
        if key not in products:
            continue
        try:
            if str(source_nm) != nm or not isinstance(observed, datetime):
                raise ValueError("identity_or_time")
            stamp = observed if observed.tzinfo else observed.replace(tzinfo=timezone.utc)
            observed_day = business_day(stamp)
            series = normalise_metric("orderHistory", {"error": False, "data": json.loads(raw)})
            if any(date.fromisoformat(point["dt"]) > observed_day for point in series["orders"]):
                raise ValueError("future_day")
        except (TypeError, ValueError):
            invalid.add(key)
            continue
        for point in series["orders"]:
            day = date.fromisoformat(point["dt"])
            if (start and day < start) or (end and day > end):
                continue
            identity = (account, nm, day)
            previous = points.get(identity)
            count = point["count"]
            if previous is None or stamp > previous["observed_at"]:
                points[identity] = {"orders": count, "observed_at": stamp,
                                    "partial": day == observed_day}
            elif stamp == previous["observed_at"] and previous["orders"] != count:
                # A tied contradictory observation is unknown until a newer observation arrives.
                previous["orders"] = None
    grouped = {}
    for (account, nm, day), point in points.items():
        grouped.setdefault((account, nm), {})[day] = point
    rows, by_day = [], {}
    for key, metadata in sorted(products.items()):
        saved_days = grouped.get(key, {})
        available = {day: value for day, value in saved_days.items() if value["orders"] is not None}
        conflicts = sum(value["orders"] is None for value in saved_days.values())
        first, last = (min(available), max(available)) if available else (None, None)
        requested_first, requested_last = start or first, end or last
        expected = ((requested_last - requested_first).days + 1
                    if requested_first and requested_last else None)
        partial = sum(value["partial"] for value in available.values())
        rows.append({**metadata, "orders": sum(v["orders"] for v in available.values()) if available else None,
                     "days_with_data": len(available), "expected_days": expected,
                     "days_without_data": expected - len(available) if expected is not None else None,
                     "partial_days": partial, "conflicting_days": conflicts,
                     "date_from": requested_first, "date_to": requested_last,
                     "observed_at": max((v["observed_at"] for v in available.values()), default=None)})
        for day, point in available.items():
            total = by_day.setdefault(day, {"date": day, "orders": 0, "products_with_data": 0,
                                           "partial_products": 0, "products_total": len(products)})
            total["orders"] += point["orders"]
            total["products_with_data"] += 1
            total["partial_products"] += int(point["partial"])
    return {"rows": rows, "by_day": [by_day[day] for day in sorted(by_day)],
            "invalid_records": len(invalid)}
