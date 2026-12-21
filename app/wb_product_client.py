from __future__ import annotations

import asyncio
from dataclasses import dataclass
from math import isfinite
from typing import Any
from urllib.parse import urlsplit

import httpx

from .wb_client import WBAPIError, network_error_message
from .wb_rate_limits import WBQuotaWait, acquire_wb_slot, defer_wb_slot, wb_retry_seconds, wb_quota_tier


@dataclass(frozen=True)
class CatalogPage:
    cards: tuple[dict[str, Any], ...]
    updated_at: str | None
    nm_id: int | None
    total: int


def parse_catalog_page(payload: dict[str, Any], limit: int) -> CatalogPage:
    """Reject malformed pages so a durable cursor never skips unseen cards."""
    if payload.get("error") is True:
        raise WBAPIError("Каталог: WB сообщил об ошибке")
    cards = payload.get("cards")
    cursor = payload.get("cursor")
    if not isinstance(cards, list) or not isinstance(cursor, dict):
        raise WBAPIError("Каталог: WB вернул некорректную страницу")
    total = cursor.get("total")
    if isinstance(total, bool) or not isinstance(total, int) or not 0 <= total <= limit or total != len(cards):
        raise WBAPIError("Каталог: WB вернул некорректный счётчик страницы")
    for card in cards:
        nm_id = card.get("nmID") if isinstance(card, dict) else None
        if isinstance(nm_id, bool) or not isinstance(nm_id, int) or nm_id <= 0:
            raise WBAPIError("Каталог: WB вернул карточку без артикула")
    if not cards:
        return CatalogPage((), None, None, 0)
    updated_at = cursor.get("updatedAt")
    nm_id = cursor.get("nmID")
    if (not isinstance(updated_at, str) or not updated_at or
            isinstance(nm_id, bool) or not isinstance(nm_id, int) or nm_id <= 0):
        raise WBAPIError("Каталог: WB вернул неполный курсор")
    return CatalogPage(tuple(cards), updated_at, nm_id, total)


def _items(payload: dict[str, Any], *keys: str) -> list[dict[str, Any]]:
    current: Any = payload
    if isinstance(payload.get("data"), dict):
        current = payload["data"]
    if not isinstance(current, dict):
        return []
    for key in keys:
        value = current.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _number(value: Any) -> int | float | None:
    if type(value) not in (str, int, float):
        return None
    try:
        parsed = float(str(value).replace(",", "."))
    except (ValueError, OverflowError):
        return None
    if not isfinite(parsed) or parsed < 0:
        return None
    return int(parsed) if parsed.is_integer() else parsed


def _discount(value: Any) -> int | float | None:
    number = _number(value)
    return number if number is not None and number <= 100 else None


def _text(*values: Any) -> str | None:
    return next((str(value).strip() for value in values
                 if type(value) in (str, int) and str(value).strip()), None)


def _photo(card: dict[str, Any]) -> str | None:
    for key in ("photos", "mediaFiles"):
        photos = card.get(key)
        if not isinstance(photos, list):
            continue
        for photo in photos:
            urls = ([photo.get(field) for field in ("big", "c516x688", "c246x328", "square", "url")]
                    if isinstance(photo, dict) else [photo])
            for value in urls:
                if not isinstance(value, str):
                    continue
                value = value.strip()
                if value.startswith("//"):
                    value = "https:" + value
                try:
                    parts = urlsplit(value)
                    if parts.scheme == "https" and parts.hostname and not parts.username and not parts.password:
                        return value
                except ValueError:
                    continue
    return None


def normalise_card(payload: dict[str, Any], nm_id: int) -> dict[str, Any] | None:
    cards = _items(payload, "cards", "items", "data")
    card = next((item for item in cards if str(item.get("nmID", item.get("nmId", ""))) == str(nm_id)), None)
    if card is None:
        return None

    dimensions = card.get("dimensions") if isinstance(card.get("dimensions"), dict) else {}
    characteristics = card.get("characteristics") if isinstance(card.get("characteristics"), list) else []
    clean_characteristics = []
    for item in characteristics:
        if not isinstance(item, dict):
            continue
        value = item.get("value")
        parts = value if isinstance(value, list) else [value]
        value = ", ".join(str(part).strip() for part in parts
                          if (type(part) in (str, int) or (type(part) is float and isfinite(part)))
                          and str(part).strip())
        if value:
            clean_characteristics.append({"name": _text(item.get("name")) or "Характеристика", "value": value})

    title = next((value.strip() for value in (card.get("title"), card.get("productName"))
                  if isinstance(value, str) and value.strip()
                  and value.strip().casefold().replace("ё", "е") != "товар не определен"), None)
    weight = _number(dimensions.get("weightBrutto"))
    return {
        "nm_id": nm_id,
        "title": title,
        "vendor_code": _text(card.get("vendorCode"), card.get("supplierArticle")),
        "brand": _text(card.get("brand")),
        "subject": _text(card.get("subjectName")),
        "description": _text(card.get("description")),
        "photo_url": _photo(card),
        "updated_at": _text(card.get("updatedAt")),
        "dimensions": {
            "length": _number(dimensions.get("length")),
            "width": _number(dimensions.get("width")),
            "height": _number(dimensions.get("height")),
            "weight": weight if weight is not None else _number(dimensions.get("weight")),
        },
        "characteristics": clean_characteristics,
    }


def normalise_price(payload: dict[str, Any], nm_id: int) -> dict[str, Any] | None:
    from .return_workspace import _currency

    goods = _items(payload, "listGoods", "goods", "items")
    good = next((item for item in goods if str(item.get("nmID", item.get("nmId", ""))) == str(nm_id)), None)
    if good is None:
        return None

    result_sizes = []
    sizes = good.get("sizes") if isinstance(good.get("sizes"), list) else []
    for size in sizes:
        if not isinstance(size, dict):
            continue
        result_sizes.append({
            "name": _text(size.get("techSizeName"), size.get("wbSize"), size.get("sizeID")) or "Размер не указан",
            "price": _number(size.get("price")),
            "discounted_price": _number(size.get("discountedPrice")),
            "club_price": _number(size.get("clubDiscountedPrice")),
        })

    prices = [item["price"] for item in result_sizes if item["price"] is not None]
    discounted = [item["discounted_price"] for item in result_sizes if item["discounted_price"] is not None]
    club = [item["club_price"] for item in result_sizes if item["club_price"] is not None]
    if not (prices or discounted or club):
        return None
    currency = _currency(good.get("currencyIsoCode4217"))
    return {
        "currency": currency,
        "currency_confirmed": currency is not None,
        "discount": _discount(good.get("discount")),
        "club_discount": _discount(good.get("clubDiscount")),
        "price": min(prices) if prices else None,
        "discounted_price": min(discounted) if discounted else None,
        "club_price": min(club) if club else None,
        "sizes": result_sizes,
    }


class WBProductClient:
    def __init__(self, token: str, content_base_url: str, prices_base_url: str, timeout: float = 25.0,
                 account_id: str = "") -> None:
        self.token = token.strip()
        self.content_base_url = content_base_url.rstrip("/")
        self.prices_base_url = prices_base_url.rstrip("/")
        self.timeout = timeout
        self._tier = wb_quota_tier(self.token)
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "WBProductClient":
        self._client = httpx.AsyncClient(timeout=self.timeout, headers=self.headers)
        return self

    async def __aexit__(self, _exc_type: Any, _exc: Any, _traceback: Any) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": self.token, "Accept": "application/json"}

    async def _request(self, method: str, url: str, label: str, **kwargs: Any) -> dict[str, Any]:
        if self._tier == "test":
            if urlsplit(url).hostname not in {"content-api-sandbox.wildberries.ru", "discounts-prices-api-sandbox.wildberries.ru"}:
                raise WBAPIError("Тестовый токен предназначен для песочницы WB.")
            group, interval = "sandbox", 1.05
        elif urlsplit(url).path.endswith("/content/v2/get/cards/list"):
            group, interval = "content_cards", 0.76
        else:
            group = "prices"
            interval = 0.61 if self._tier in {"service", "personal"} else 900.05
        response: httpx.Response | None = None
        for attempt in range(3):
            try:
                await acquire_wb_slot(self.token, group, interval)
            except WBQuotaWait as exc:
                raise WBAPIError(f"{label}: {exc}") from exc
            try:
                if self._client is not None:
                    response = await self._client.request(method, url, **kwargs)
                else:
                    async with httpx.AsyncClient(timeout=self.timeout, headers=self.headers) as client:
                        response = await client.request(method, url, **kwargs)
            except httpx.RequestError as exc:
                if attempt < 2:
                    await asyncio.sleep(0.7 * (attempt + 1))
                    continue
                raise WBAPIError(network_error_message(label, url, exc)) from exc
            if response.status_code == 429:
                has_hint = any(response.headers.get(key) for key in ("Retry-After", "X-Ratelimit-Retry"))
                delay = wb_retry_seconds(response.headers, interval if has_hint else max(interval, 60.0))
                defer_wb_slot(self.token, group, delay)
                if attempt < 2 and delay <= 4:
                    continue
                raise WBAPIError(f"{label}: WB API 429. {WBQuotaWait(delay)}")
            if response.status_code in {500, 502, 503, 504} and attempt < 2:
                await asyncio.sleep(0.8 * (attempt + 1))
                continue
            break
        if response is None:
            raise WBAPIError(f"{label}: WB не вернул ответ")
        if response.status_code >= 400:
            if response.status_code in {401, 403}:
                raise WBAPIError(f"{label}: токен не имеет нужного доступа (WB API {response.status_code})")
            raise WBAPIError(f"{label}: WB API {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise WBAPIError(f"{label}: WB вернул ответ не в JSON") from exc
        return payload if isinstance(payload, dict) else {"result": payload}

    async def get_card(self, nm_id: int) -> dict[str, Any] | None:
        payload = await self._request(
            "POST",
            f"{self.content_base_url}/content/v2/get/cards/list",
            "Карточка товара",
            json={
                "settings": {
                    "sort": {"ascending": False},
                    "filter": {"textSearch": str(nm_id), "withPhoto": -1},
                    "cursor": {"limit": 100},
                }
            },
        )
        return normalise_card(payload, nm_id)

    async def get_cards_page(self, cursor: tuple[str, int] | None = None, limit: int = 100) -> CatalogPage:
        if not 1 <= limit <= 100:
            raise ValueError("catalog_page_limit_invalid")
        request_cursor: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            request_cursor.update({"updatedAt": cursor[0], "nmID": cursor[1]})
        payload = await self._request(
            "POST",
            f"{self.content_base_url}/content/v2/get/cards/list",
            "Каталог товаров",
            json={"settings": {
                "sort": {"ascending": True},
                "filter": {"withPhoto": -1},
                "cursor": request_cursor,
            }},
        )
        return parse_catalog_page(payload, limit)

    async def get_price(self, nm_id: int) -> dict[str, Any] | None:
        payload = await self._request(
            "GET",
            f"{self.prices_base_url}/api/v2/list/goods/filter",
            "Цена товара",
            params={"limit": 100, "filterNmID": nm_id},
        )
        return normalise_price(payload, nm_id)
