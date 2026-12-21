"""Pure request and response adapters for the D/E, H/I and K/L product columns."""

import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

PUBLIC_URL = "https://card.wb.ru/cards/v4/detail"
RATING_URL = "https://seller-analytics-api.wildberries.ru/api/analytics/v2/item-rating"
STOCK_URL = "https://seller-analytics-api.wildberries.ru/api/v2/stocks-report/products/products"
PUBLIC_BATCH_SIZE = 50
PAGE_SIZE = 1000
_STOCK_FIELDS = {"wb": "wb_stock", "mp": "seller_stock"}


def _nm(value):
    if type(value) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,15}", str(value)) or int(value) >= 2**53:
        raise ValueError("invalid_nm")
    return str(value)


def _articles(nms, limit):
    if not isinstance(nms, (list, tuple)) or not nms or len(nms) > limit:
        raise ValueError("invalid_article_batch")
    return list(dict.fromkeys(_nm(nm) for nm in nms))


def public_params(nms):
    return {
        "appType": "1", "curr": "rub", "dest": "-1257786", "spp": "30",
        "hide_vflags": "4294967296", "hide_dtype": "15", "ab_testing": "false",
        "nm": ";".join(_articles(nms, PUBLIC_BATCH_SIZE)),
    }


def _page(yesterday, offset, days, order):
    if type(offset) is not int or offset < 0:
        raise ValueError("invalid_offset")
    try:
        end = date.fromisoformat(yesterday)
        start = end - timedelta(days=days - 1)
    except (ValueError, TypeError, OverflowError):
        raise ValueError("invalid_report_date") from None
    if yesterday != end.isoformat():
        raise ValueError("invalid_report_date")
    return {
        "currentPeriod": {"start": start.isoformat(), "end": yesterday},
        "orderBy": {"field": order, "mode": "desc"},
        "limit": PAGE_SIZE, "offset": offset,
    }


def rating_payload(nms, yesterday, offset=0):
    return {
        **_page(yesterday, offset, 365, "feedbackCount"),
        "nmIds": [int(nm) for nm in _articles(nms, PAGE_SIZE)],
        "subjectIds": [], "brandNames": [], "tagIds": [], "isNotIncludeNMsWithoutSales": False,
    }


def _stock_field(kind):
    if not isinstance(kind, str) or kind not in _STOCK_FIELDS:
        raise ValueError("invalid_stock_type")
    return _STOCK_FIELDS[kind]


def stock_payload(nms, yesterday, kind, offset=0):
    _stock_field(kind)
    # The stock API spells the same identifiers differently from item-rating.
    return {
        **_page(yesterday, offset, 1, "stockCount"),
        "nmIDs": [int(nm) for nm in _articles(nms, PAGE_SIZE)],
        "subjectIDs": [], "brandNames": [], "tagIDs": [], "availabilityFilters": [],
        "stockType": kind, "skipDeletedNm": False,
    }


def _checked(obj):
    if not isinstance(obj, dict):
        raise ValueError("invalid_product_response")
    if (obj.get("error") or obj.get("errors") or obj.get("errorText") or obj.get("errorMessage")
            or obj.get("success") is False or obj.get("ok") is False
            or re.fullmatch(r"error|failed|[45]\d\d", str(obj.get("status", "")), re.I)):
        raise ValueError("product_api_error")
    return obj


def _items(payload, *keys, groups=False):
    root = _checked(payload)
    containers = [root]
    if root.get("data") is not None:
        containers.insert(0, _checked(root["data"]))
    if groups and isinstance(root.get("result"), dict):
        result = _checked(root["result"])
        if result.get("data") is not None:
            containers.append(_checked(result["data"]))
    for key in keys:
        for obj in containers:
            if key in obj:
                if not isinstance(obj[key], list):
                    raise ValueError("invalid_product_list")
                return obj[key]
    if groups:
        for obj in containers:
            if "distributionGroups" in obj:
                parts = obj["distributionGroups"]
                if not isinstance(parts, list):
                    raise ValueError("invalid_product_groups")
                return [item for part in parts for item in _items(part, "items")]
    raise ValueError("missing_product_list")


def _first(obj, *keys):
    return next((obj[k] for k in keys if obj.get(k) is not None and obj[k] != ""), None)


def _metric(value):
    return _first(_checked(value), "current", "value", "total") if isinstance(value, dict) else value


def _number(value, field):
    if type(value) not in (int, float, str):
        raise ValueError("invalid_product_metric")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("invalid_product_metric") from None
    if not number.is_finite() or (field != "wb_count" and number < 0):
        raise ValueError("invalid_product_metric")
    if field.endswith("_rating"):
        if number > 5:
            raise ValueError("invalid_product_rating")
        return float(number)
    if number != number.to_integral_value() or number.copy_abs() >= 2**53:
        raise ValueError("invalid_product_count")
    return int(number)


def _parse(items, expected, aliases, fields):
    expected = set(expected)
    seen = {}
    for item in items:
        _checked(item)
        ids = {_nm(item[k]) for k in aliases if item.get(k) is not None}
        if len(ids) != 1 or not ids.issubset(expected):
            raise ValueError("unexpected_product_nm")
        nm = ids.pop()
        values = {k: _number(v, k) for k, v in fields(item).items() if v is not None and v != ""}
        if nm in seen and seen[nm] != values:
            raise ValueError("conflicting_product_rows")
        seen[nm] = values
    return {nm: values for nm, values in seen.items() if values}


def parse_public(payload, nms):
    def fields(item):
        return {"public_rating": _first(item, "reviewRating", "nmReviewRating"),
                "public_count": _first(item, "feedbacks", "nmFeedbacks")}

    return _parse(_items(payload, "products"), _articles(nms, PUBLIC_BATCH_SIZE),
                  ("id", "nmId", "nm_id", "nmID"), fields)


def parse_rating(payload, nms):
    def fields(item):
        # Column I preserves feedbackCount exactly, including negative values.
        return {"wb_rating": _metric(item.get("feedbackRating")), "wb_count": _metric(item.get("feedbackCount"))}

    return _parse(_items(payload, "cards", "items", groups=True), _articles(nms, PAGE_SIZE),
                  ("nmId", "nmID", "id"), fields)


def parse_stock(payload, nms, kind):
    field = _stock_field(kind)

    def fields(item):
        metrics = _checked(item["metrics"]) if item.get("metrics") is not None else {}
        value = _first(metrics, "stockCount")
        return {field: value if value is not None else item.get("stockCount")}

    return _parse(_items(payload, "items"), _articles(nms, PAGE_SIZE), ("nmID", "nmId"), fields)
