"""Pure conversions shared by case importers and the cached order card."""
from __future__ import annotations

import json
from math import isfinite
from datetime import datetime, timezone
from typing import Any

from .models import Chat


def _json(value: str | None, fallback: Any) -> Any:
    try:
        return json.loads(value or "")
    except (TypeError, ValueError):
        return fallback


def _pick(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return value
    return default


def _datetime(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        timestamp = value / 1000 if value > 10_000_000_000 else value
        try:
            return datetime.fromtimestamp(timestamp, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _float(value: Any) -> float | None:
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        return float(str(value).replace(",", "."))
    except ValueError:
        return None


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _good_card(chat: Chat) -> dict[str, Any]:
    raw = _json(chat.raw_json, {})
    if not isinstance(raw, dict):
        return {}
    value = raw.get("goodCard") or raw.get("good") or raw.get("product")
    return value if isinstance(value, dict) else {}


def _real_title(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if value and value.casefold().replace("ё", "е") != "товар не определен" else None


def fallback_product(chat: Chat) -> dict[str, Any]:
    return {
        "nm_id": int(chat.article) if chat.article and chat.article.isdigit() else chat.article,
        "title": _real_title(chat.product),
        "vendor_code": chat.seller_article,
        "brand": None,
        "subject": None,
        "description": None,
        "photo_url": None,
        "updated_at": None,
        "dimensions": {"length": None, "width": None, "height": None, "weight": None},
        "characteristics": [],
    }


def _product_matches(data, nm_id):
    # Older price snapshots only have the cabinet + article key on the DB row.
    return isinstance(data, dict) and all(
        str(data[key]) == nm_id for key in ("nm_id", "nmId", "nmID") if key in data
    )


def _has_product_price(data):
    return isinstance(data, dict) and any(
        type(value) in (int, float) and isfinite(value) and value >= 0
        for value in (data.get("price"), data.get("discounted_price"), data.get("club_price"))
    )


def _return_detail(raw: dict[str, Any], keys: tuple[str, ...]) -> Any:
    """Ищет реквизит заявки, не заходя в actions и не путая причину с названием кнопки."""
    for key in keys:
        value = raw.get(key)
        if value not in (None, "", [], {}):
            return value
    for container_key in ("claim", "request", "details", "productDetails"):
        container = raw.get(container_key)
        if not isinstance(container, dict):
            continue
        for key in keys:
            value = container.get(key)
            if value not in (None, "", [], {}):
                return value
    return None


def _history_price(raw):
    from .return_workspace import _currency

    amount = _float(raw.get("finishedPrice"))
    currency = _currency(_pick(raw, "currencyCode", "currency", "currency_code"))
    return (abs(amount) if amount is not None and isfinite(amount) else None), currency
