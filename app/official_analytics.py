"""Read-only Analytics API snapshots; separate from AdsPower/F12 observations."""

from __future__ import annotations

import json
import hashlib
import math
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError

from .wb_rate_limits import wb_http_status, WBQuotaWait, acquire_wb_slot, defer_wb_slot, wb_retry_seconds, wb_quota_tier

from .config import Settings
from .models import ItemRatingSnapshot, OfficialOrderFeedSnapshot, SyncState, utcnow


MOSCOW = ZoneInfo("Europe/Moscow")
RATING_SOURCE = "item_rating_api"
FEED_SOURCE = "order_feed_api"


def _state(db: Session, account_id: str, source: str) -> SyncState:
    state = db.scalar(select(SyncState).where(SyncState.account_id == account_id, SyncState.source == source))
    if state is None:
        state = SyncState(account_id=account_id, source=source)
        db.add(state)
        db.flush()
    return state


def _cursor(value: str | None) -> dict[str, Any]:
    try:
        result = json.loads(value or "{}")
        return result if isinstance(result, dict) else {}
    except (ValueError, TypeError):
        return {}


def _due(state: SyncState, minutes: int) -> bool:
    if state.last_sync_at is None:
        return True
    last = state.last_sync_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=utcnow().tzinfo)
    # 429 is throttled for three hours; never retry WB on every local sync loop.
    if state.status == "error" and wb_http_status(state.last_error) == 429:
        minutes = max(minutes, 180)
    elif state.status == "error" and wb_http_status(state.last_error) in (401, 403):
        minutes = max(minutes, 24 * 60)
    return utcnow() - last >= timedelta(minutes=minutes)


def _number(value: Any) -> int | None:
    try:
        return int(value) if value is not None and not isinstance(value, bool) else None
    except (ValueError, TypeError):
        return None


def _metric(item: dict[str, Any], key: str, value: str = "current") -> Any:
    source = item.get(key)
    return source.get(value, source.get("value", source.get("total"))) if isinstance(source, dict) else source


class AnalyticsError(RuntimeError):
    """Fixed messages only. Never store provider payloads or transport details."""


def _failure(db: Session, account_id: str, source: str, exc: Exception) -> dict[str, str]:
    db.rollback()
    state = _state(db, account_id, source)
    if isinstance(exc, (AnalyticsError, WBQuotaWait)):
        reason = str(exc)
    elif isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        reason = "Истекло время ожидания ответа WB. CRM повторит загрузку по расписанию."
    elif isinstance(exc, httpx.ProxyError):
        reason = "Ошибка подключения к WB через прокси."
    elif isinstance(exc, httpx.RequestError):
        reason = "Не удалось получить ответ WB. Проверьте подключение к сети."
    elif isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        reason = "Не удалось прочитать ответ WB. Получен неверный формат данных."
    elif isinstance(exc, SQLAlchemyError):
        reason = "Не удалось сохранить страницу в локальной базе CRM."
    else:
        reason = "Не удалось обработать страницу аналитики WB. Повтор по расписанию."
    state.last_sync_at = utcnow()
    state.status = "error"
    state.last_error = reason
    db.commit()
    return {"error": reason}


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _page_digest(records, cursor):
    digest = hashlib.sha256(json.dumps(sorted(records)).encode()).hexdigest()
    if digest == cursor.get("page"):
        raise AnalyticsError("WB повторил предыдущую страницу. Загрузка остановлена до следующей проверки.")
    return digest


def _existing(db, model, key, account_id, records):
    ids = list(records)
    result = {}
    for start in range(0, len(ids), 500):
        batch = select(model).where(model.account_id == account_id,
                                    key.in_(ids[start:start + 500]))
        result.update((getattr(row, key.key), row) for row in db.scalars(batch))
    return result


def _unique_page(items, *, orders=False):
    records = {}
    for item in items:
        if not isinstance(item, dict):
            raise AnalyticsError("WB вернул некорректную строку. Страница не обновлена.")
        if orders:
            key = item.get("srid")
            if not isinstance(key, str) or not key.strip() or len(key) > 180:
                raise AnalyticsError("Не удалось определить номер позиции заказа WB.")
        else:
            key = str(item.get("nmId"))
            if not key.isascii() or not key.isdigit() or len(key) > 80 or int(key) == 0:
                raise AnalyticsError("Не удалось определить артикул WB.")
            key = str(int(key))
        previous = records.get(key)
        if previous and previous != item:
            old = _timestamp(previous.get("updatedAt")) if orders else None
            new = _timestamp(item.get("updatedAt")) if orders else None
            if not old or not new or new == old:
                raise AnalyticsError("WB вернул разные данные для одной позиции. Страница не обновлена.")
            if new < old:
                continue
        records[key] = item
    return records


def _finish(db, state, records, changed, cursor):
    state.last_sync_at = utcnow()
    state.last_result_count = len(records)
    state.last_changed = changed
    state.last_error = None
    state.status = "partial" if cursor else "success"
    state.cursor = json.dumps(cursor) if cursor else None
    if not cursor:
        state.last_success_at = state.last_sync_at
    if changed:
        state.last_change_at = state.last_sync_at
    db.commit()
    return {"items": len(records), "partial": bool(cursor), "changed": changed}


def _content(row):
    return tuple(getattr(row, c.name) for c in row.__table__.columns
                 if c.name not in {"id", "observed_at"})


def analytics_interval(source: str, state: SyncState | None, token: str) -> int:
    if source == FEED_SOURCE and wb_quota_tier(token) not in ("personal", "service"):
        return 180
    if state and _cursor(state.cursor):
        return 1
    return 60 if source == RATING_SOURCE else 180


class AnalyticsClient:
    def __init__(self, token: str, base_url: str, *, report_account=None, settings=None):
        self.report_account = report_account
        self.settings = settings
        self.token = token
        self.base_url = base_url.rstrip("/")

    async def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        tier = wb_quota_tier(self.token)
        if tier == "test":
            raise AnalyticsError("Этот отчёт WB недоступен для тестового токена.")
        premium = tier in ("personal", "service")
        if path == "/api/analytics/v2/item-rating":
            if not premium and self.report_account and self.settings and self.report_account.startswith("wb_"):
                from .product_report_access import ANALYTICS, verified_for_reports
                premium = self.base_url == ANALYTICS and await verified_for_reports(self.token, self.report_account, self.settings)
            if not premium:
                raise AnalyticsError("Для отчёта рейтинга нужно независимое подтверждение персонального или сервисного токена WB.")
            group, interval = "item_rating", 20.05
        elif path == "/api/analytics/v1/order-feed":
            group, interval = "order_feed", 60.05 if premium else 10800.05
        else:
            raise AnalyticsError("Неизвестный метод аналитики WB.")
        await acquire_wb_slot(self.token, group, interval)
        async with httpx.AsyncClient(timeout=40.0, headers={"Authorization": self.token, "Accept": "application/json"}) as client:
            response = await client.post(f"{self.base_url}{path}", json=body)
        if not 200 <= response.status_code < 300:
            if response.status_code in (401, 403):
                raise AnalyticsError(f"WB API {response.status_code}: токен не имеет доступа к категории «Аналитика»")
            if response.status_code == 429:
                wait = wb_retry_seconds(response.headers, interval)
                defer_wb_slot(self.token, group, wait)
                raise AnalyticsError(f"WB API 429: повтор возможен не ранее чем через {math.ceil(wait)} с.")
            raise AnalyticsError(f"WB API {response.status_code}: отчёт пока недоступен")
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            raise AnalyticsError("WB Analytics API вернул неожиданный формат")
        return payload["data"]


async def sync_item_rating(db: Session, settings: Settings, account_id: str, token: str, *, client: AnalyticsClient | None = None) -> dict[str, Any]:
    state = _state(db, account_id, RATING_SOURCE)
    cursor = _cursor(state.cursor)
    if (not (account_id.startswith("wb_") and state.status == "error" and _due(state, 5) and
             (state.last_error or "").startswith("Для отчёта рейтинга нужно независимое подтверждение"))
            and not _due(state, analytics_interval(RATING_SOURCE, state, token))):
        return {"skipped": True}
    # WB limits this report to the last 365 calendar days, ending yesterday.
    end = datetime.now(MOSCOW).date() - timedelta(days=1)
    start = end - timedelta(days=364)
    period = {"start": start.isoformat(), "end": end.isoformat()}
    # Never use yesterday's offset with a different rating window after midnight.
    if cursor.get("period") != period:
        cursor = {}
    offset = _number(cursor.get("offset")) or 0
    body = {"currentPeriod": period,
            "orderBy": {"field": "feedbackCount", "mode": "desc"}, "limit": 1000, "offset": offset}
    try:
        data = await (client or AnalyticsClient(token, settings.wb_analytics_api_base_url,
            report_account=account_id, settings=settings)).post("/api/analytics/v2/item-rating", body)
        items = data.get("items", data.get("cards"))
        if items is None and isinstance(data.get("distributionGroups"), list):
            items = [item for group in data["distributionGroups"] for item in group["items"]]
        if not isinstance(items, list):
            raise AnalyticsError("WB Analytics API: список товаров отсутствует")
        records = _unique_page(items)
        fingerprint = _page_digest(records, cursor)
        existing = _existing(db, ItemRatingSnapshot, ItemRatingSnapshot.nm_id, account_id, records)
        changed = False
        for nm_id, item in records.items():
            row = existing.get(nm_id)
            before = _content(row) if row is not None else None
            if row is None:
                row = ItemRatingSnapshot(account_id=account_id, nm_id=nm_id)
                db.add(row)
            row.title = str(item.get("title") or "")[:300] or None
            rating = _metric(item, "feedbackRating")
            if rating is not None and (type(rating) not in (int, float) or not 0 <= rating <= 5):
                raise AnalyticsError("WB вернул некорректный рейтинг. Страница не обновлена.")
            row.feedback_rating = float(rating) if rating is not None else None
            row.feedback_count = _number(_metric(item, "feedbackCount"))
            for field, key in (("five_star", "fiveStar"), ("four_star", "fourStar"), ("three_star", "threeStar"), ("two_star", "twoStar"), ("one_star", "oneStar")):
                setattr(row, field, _number(_metric(item, key)))
            row.disqualified = _number(item.get("disqualified"))
            row.is_shadowed = item.get("isShadowed") if isinstance(item.get("isShadowed"), bool) else None
            row.period_start = start.isoformat()
            row.period_end = end.isoformat()
            row.observed_at = utcnow()
            changed |= before != _content(row)
        following = {"offset": offset + len(items), "period": period, "page": fingerprint} if len(items) == 1000 else None
        result = _finish(db, state, records, changed, following)
        if account_id.startswith("wb_") and records:
            from .product_result_api import parse_rating
            from .product_result_store import save_metrics
            import logging
            import sqlite3
            try:
                figures = parse_rating({"items": list(records.values())}, list(records))
                save_metrics(db, account_id, figures, utcnow())
            except (ValueError, sqlite3.Error):
                logging.getLogger(__name__).warning("Product history cache unavailable")
        return result
    except Exception as exc:
        return _failure(db, account_id, RATING_SOURCE, exc)


async def sync_order_feed(db: Session, settings: Settings, account_id: str, token: str, *, client: AnalyticsClient | None = None) -> dict[str, Any]:
    from .return_workspace import _currency
    state = _state(db, account_id, FEED_SOURCE)
    cursor = _cursor(state.cursor)
    if not _due(state, analytics_interval(FEED_SOURCE, state, token)):
        return {"skipped": True}
    now = datetime.now(MOSCOW)
    period = cursor.get("period") if isinstance(cursor.get("period"), dict) else {
        "start": (now - timedelta(days=30)).isoformat(), "end": now.isoformat(),
    }
    offset = _number(cursor.get("offset")) or 0
    pagination: dict[str, Any] = {"offset": offset, "limit": 1000}
    if cursor.get("snapshotTime"):
        pagination["snapshotTime"] = cursor["snapshotTime"]
    body = {"selectedPeriod": period, "pagination": pagination}
    try:
        data = await (client or AnalyticsClient(token, settings.wb_analytics_api_base_url)).post("/api/analytics/v1/order-feed", body)
        currency = _currency(data.get("currency"))
        orders = data.get("orders")
        if not isinstance(orders, list):
            raise AnalyticsError("WB Analytics API: строки заказов отсутствуют")
        records = _unique_page(orders, orders=True)
        fingerprint = _page_digest(records, cursor)
        existing = _existing(db, OfficialOrderFeedSnapshot, OfficialOrderFeedSnapshot.srid, account_id, records)
        changed = False
        for srid, item in records.items():
            row = existing.get(srid)
            before = _content(row) if row is not None else None
            previous = _timestamp(row.updated_at_wb) if row is not None else None
            actual = _timestamp(item.get("updatedAt"))
            if previous and (not actual or actual < previous):
                continue
            if row is None:
                row = OfficialOrderFeedSnapshot(account_id=account_id, srid=srid)
                db.add(row)
            row.nm_id = str(item["nmId"]) if _number(item.get("nmId")) is not None else None
            row.status = str(item.get("status") or "")[:80] or None
            row.cancel_type = str(item.get("cancelType") or "")[:80] or None
            row.created_at_wb = str(item.get("createdAt") or "")[:80] or None
            row.updated_at_wb = str(item.get("updatedAt") or "")[:80] or None
            price = item.get("sellerPrice")
            if price is not None and (type(price) not in (float, int) or not math.isfinite(price)):
                raise AnalyticsError("WB вернул некорректную цену. Страница не обновлена.")
            row.seller_price = float(price) if price is not None else None
            row.currency = currency
            row.warehouse_name = str(item.get("warehouseName") or "")[:180] or None
            row.is_mp = item.get("isMp") if isinstance(item.get("isMp"), bool) else None
            row.is_b2b = item.get("isB2b") if isinstance(item.get("isB2b"), bool) else None
            row.observed_at = utcnow()
            changed |= before != _content(row)
        following = None
        if len(orders) == 1000:
            snapshot = cursor.get("snapshotTime") or data.get("snapshotTime")
            if not _timestamp(snapshot):
                raise AnalyticsError("WB не указал момент формирования ленты. Нельзя продолжить загрузку.")
            following = {"offset": offset + len(orders), "snapshotTime": snapshot,
                         "period": period, "page": fingerprint}
        return _finish(db, state, records, changed, following)
    except Exception as exc:
        return _failure(db, account_id, FEED_SOURCE, exc)
