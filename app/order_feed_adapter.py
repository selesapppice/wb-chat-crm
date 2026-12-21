"""Conservative projection of the order feed observed in a WB seller cabinet.

This module does not join feed orders to chats. A matching identifier has not
yet been verified against a real chat, and the unit of ``price.seller`` has not
been confirmed. Keep the latter as a raw number, never as a displayed amount.
"""

from __future__ import annotations

import math
import re
from typing import Any
from urllib.parse import urlsplit


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any, limit: int = 180) -> str | None:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    result = str(value).strip()
    return result[:limit] if result else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _nonnegative_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def safe_product_photo(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 500 or not value.isascii() or any(ch.isspace() for ch in value):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if (parsed.scheme != "https" or not re.fullmatch(r"basket-\d+\.wbbasket\.ru", parsed.netloc, re.I)
            or parsed.query or parsed.fragment or ".." in parsed.path
            or not re.fullmatch(r"/vol[\w/.-]+\.(?:webp|jpg|jpeg|png)", parsed.path, re.I)):
        return None
    return value


def project_order_feed(response: Any) -> dict[str, Any]:
    """Return vetted fields only from ``data.orders[]`` of the observed feed.

    Addresses/destinations, sticker IDs, raw request filters, and the opaque
    pagination cursor are intentionally excluded from the projection.
    """
    data = _object(_object(response).get("data"))
    entries = data.get("orders")
    if not isinstance(entries, list):
        return {"orders": [], "has_more": False}

    projected: list[dict[str, Any]] = []
    for entry in entries[:1000]:
        row = _object(entry)
        order = _object(row.get("order"))
        product = _object(row.get("product"))
        feed_order_id = _text(order.get("id"))
        if not feed_order_id:
            continue
        price = _object(order.get("price"))
        delivery = _object(order.get("deliveryTime"))
        projected.append({
            "feed_order_id": feed_order_id,
            "status_raw": _text(order.get("status"), 80),
            "cancel_type_raw": _text(order.get("cancelType"), 80),
            "created_raw": _text(order.get("created"), 80),
            "updated_raw": _text(order.get("updated"), 80),
            "is_mp": order.get("isMp") if isinstance(order.get("isMp"), bool) else None,
            "is_b2b": order.get("isB2b") if isinstance(order.get("isB2b"), bool) else None,
            "seller_price_raw": _number(price.get("seller")),
            "warehouse_title": _text(_object(order.get("warehouse")).get("title"), 180),
            "delivery_days": _nonnegative_int(delivery.get("days")),
            "delivery_hours": _nonnegative_int(delivery.get("hours")),
            "product_id_raw": _text(product.get("id"), 80),
            "product_name": _text(product.get("name"), 300),
            "vendor_code": _text(product.get("vendorCode"), 120),
            "brand_name": _text(product.get("brandName"), 180),
            "subject_name": _text(product.get("subjectName"), 180),
            "product_photo_url": safe_product_photo(product.get("photoURL")),
            "feedback_rating_raw": _number(product.get("feedbackRating")),
            "product_rating_raw": _number(product.get("productRating")),
        })

    # The cursor itself is an opaque account-scoped value and stays out of the
    # saved projection. Its presence only signals that more pages may exist.
    return {"orders": projected, "has_more": bool(_object(data.get("pageInfo")).get("cursor"))}
