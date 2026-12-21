from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .wb_rate_limits import wb_http_status
from .account_registry import official_supplier_id
from .config import Settings
from .case_fields import (
    _aware, _datetime, _float, _good_card, _has_product_price, _history_price as _history_price,
    _json, _pick, _product_matches, _real_title as _real_title, _return_detail as _return_detail, fallback_product as fallback_product,
)
from .case_cards import case_card_payload as case_card_payload, demo_case_card as demo_case_card
from .models import (
    Account,
    Chat,
    ManagerReportRevision,
    Message,
    OfficialOrderFeedSnapshot,
    SalesReportOperation,
    SellerProductFeedbackReport, SellerProductDetail,
    OrderSnapshot,
    ProductSnapshot,
    ReturnHistorySnapshot,
    ReturnScanProgress,
    ReturnSnapshot,
    ReviewSnapshot,
    ReviewVersion,
    SyncState,
    utcnow,
)
from .return_scan import read_scan, save_scan_page
from .product_report_access import cached_case_seller, refresh_case_seller
from .wb_case_client import IncompleteReturnList, WBCaseClient, basic_wb_token, pick_nested
from .wb_product_client import WBProductClient
from .wb_product_client import normalise_card
from .wb_token_identity import TokenIdentityError, check_account_binding
from .question_repository import sync_question_cache
from .communication_quota import background_source_order, list_refresh_minutes, reserve_list_turn, verified_communication_reads
from .feedback_paging import sync_feedback_pages
from .official_analytics import sync_item_rating, sync_order_feed
from .review_f12 import merge_official_review_raw, review_raw, review_text
from .review_answer_evidence import LIST_FILTER_KEY, answer_signature, has_text
from .return_f12 import official_return_json
from .return_decisions import decision_options, reconcile_return_attempts
from .negative_events import observe_rating


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _is_stale(value: datetime | None, minutes: int) -> bool:
    aware = _aware(value)
    return aware is None or aware < utcnow() - timedelta(minutes=max(minutes, 1))


def _source_is_stale(state: SyncState, minutes: int) -> bool:
    # WB 429 applies to the source even when a manual or background cycle asks again.
    if wb_http_status(state.last_error) == 429:
        minutes = max(minutes, 180)
    elif wb_http_status(state.last_error) in (401, 403):
        minutes = max(minutes, 24 * 60)
    return _is_stale(state.last_sync_at, minutes)


def cache_order_batch(session, account_id, chats, cache=None):
    """Avoid thousands of individual lookups on a full archive reconciliation."""
    from .return_links import RID, identifiers

    chats = list(chats)
    cache = cache or cache_order_from_chat
    if not chats:
        return 0
    duplicates, seen = set(), set()
    for chat in chats:
        for rid in identifiers(_good_card(chat), RID):
            if rid in seen:
                duplicates.add(rid)
            seen.add(rid)
    indexed = None
    if len(chats) > 80:
        indexed = {}
        ids = sorted(seen - duplicates)
        for start in range(0, len(ids), 500):
            rows = session.scalars(select(OrderSnapshot).where(
                OrderSnapshot.account_id == account_id, OrderSnapshot.rid.in_(ids[start:start + 500])))
            indexed.update((row.rid, row) for row in rows)
    count = 0
    for chat in chats:
        if chat.account_id != account_id or (duplicates and identifiers(_good_card(chat), RID) & duplicates):
            continue
        row = cache(session, chat) if indexed is None else cache_order_from_chat(session, chat, indexed=indexed)
        if row is not None:
            count += 1
    return count


def cache_order_from_chat(session: Session, chat: Chat, *, indexed=None) -> OrderSnapshot | None:
    from .return_links import RID, identifiers, order_chat_agrees
    from .return_workspace import _currency

    good = _good_card(chat)
    rids = identifiers(good, RID)
    if len(rids) != 1:
        return None
    rid = next(iter(rids))
    snapshot = indexed.get(rid) if indexed is not None else session.scalar(
        select(OrderSnapshot).where(OrderSnapshot.account_id == chat.account_id, OrderSnapshot.rid == rid)
    )
    if not order_chat_agrees(chat, snapshot, rid, require_card_rid=True):
        return None
    is_new = snapshot is None
    if is_new:
        snapshot = OrderSnapshot(account_id=chat.account_id, rid=rid, source="chat")
        session.add(snapshot)
    before = (
        snapshot.chat_id,
        snapshot.nm_id,
        snapshot.order_price,
        snapshot.currency,
        snapshot.order_date,
        snapshot.need_refund,
    )
    snapshot.chat_id = chat.id
    snapshot.nm_id = str(_pick(good, "nmID", "nmId", default=chat.article or snapshot.nm_id or "")) or None
    if snapshot.source in (None, "chat") and _pick(good, "price", "salePrice") is not None:
        snapshot.order_price = _float(_pick(good, "price", "salePrice"))
        snapshot.currency = _currency(_pick(good, "priceCurrency", "currency"))
    chat_date = _datetime(_pick(good, "date", "orderDate", "createdAt"))
    if chat_date and chat_date.year >= 2000:
        snapshot.order_date = chat_date
    need_refund = _pick(good, "needRefund", default=snapshot.need_refund)
    snapshot.need_refund = need_refund if isinstance(need_refund, bool) else snapshot.need_refund
    if snapshot.source in (None, "chat"):
        snapshot.raw_json = json.dumps(good, ensure_ascii=False, default=str)
    after = (
        snapshot.chat_id,
        snapshot.nm_id,
        snapshot.order_price,
        snapshot.currency,
        snapshot.order_date,
        snapshot.need_refund,
    )
    if is_new or before != after:
        snapshot.refreshed_at = utcnow()
    return snapshot


def _state(session: Session, account_id: str, source: str) -> SyncState:
    value = session.scalar(select(SyncState).where(SyncState.account_id == account_id, SyncState.source == source))
    if value is None:
        value = SyncState(account_id=account_id, source=source)
        session.add(value)
        session.flush()
    return value


def _safe_error(exc: Exception, token: str) -> str:
    value = str(exc).strip() or 'Не удалось обновить данные WB. Причина не указана.'
    return value.replace(token, "[токен скрыт]")[:1000] if token else value[:1000]


def record_source_failure(session: Session, account_id: str, source: str, exc: Exception, token: str) -> dict:
    session.rollback()
    state = _state(session, account_id, source)
    state.last_sync_at = utcnow()
    state.status = "error"
    message = _safe_error(exc, token)[:300]
    state.last_error = message
    session.commit()
    return {"error": message, "changed": False}


def _catalog_cursor(value: str | None) -> tuple[str, int] | None:
    if not value:
        return None
    data = _json(value, None)
    if not isinstance(data, dict):
        raise ValueError("catalog_cursor_invalid")
    updated_at, nm_id = data.get("updatedAt"), data.get("nmID")
    if (not isinstance(updated_at, str) or not updated_at or
            isinstance(nm_id, bool) or not isinstance(nm_id, int) or nm_id <= 0):
        raise ValueError("catalog_cursor_invalid")
    return updated_at, nm_id


_CATALOG_ONLY = object()


def _card_fields(card, previous):
    """Carry forward only fields from the same article and remember their age."""
    fields = dict(card)
    retained = []
    for key in ("title", "brand", "subject", "description", "vendor_code", "photo_url",
                "updated_at", "characteristics"):
        current, prior = fields.get(key), previous.get(key)
        if key == "title":
            current, prior = _real_title(current), _real_title(prior)
            fields[key] = current
        if not current and prior:
            fields[key] = prior
            retained.append(key)
    dimensions = dict(fields["dimensions"]) if isinstance(fields.get("dimensions"), dict) else {}
    prior = previous.get("dimensions")
    if isinstance(prior, dict):
        for key in ("length", "width", "height", "weight"):
            if dimensions.get(key) is None and prior.get(key) is not None:
                dimensions[key] = prior[key]
                retained.append("dimensions." + key)
    if dimensions:
        fields["dimensions"] = dimensions
    return fields, retained


def _has_card_data(card):
    dimensions = card.get("dimensions")
    return bool(_real_title(card.get("title")) or any(
        card.get(k) for k in ("vendor_code", "brand", "subject", "description", "photo_url", "characteristics")
    ) or (isinstance(dimensions, dict) and any(value is not None for value in dimensions.values())))


def _quote_incomplete(old, new):
    # Never combine amounts from different observations into a fictitious discount.
    if not old:
        return False
    if old.get("currency_confirmed") and not new.get("currency"):
        return True
    if new.get("currency") != old.get("currency"):
        return False
    keys = ("price", "discounted_price", "club_price")
    if any(old.get(key) is not None and new.get(key) is None for key in keys):
        return True
    old_sizes, new_sizes = old.get("sizes"), new.get("sizes")
    return isinstance(old_sizes, list) and bool(old_sizes) and not new_sizes


def _store_product_parts(snapshot, card, price=_CATALOG_ONLY, *, error=None):
    """The poll timestamp is separate from the age of each displayed block."""
    nm_id = snapshot.nm_id
    old = _json(snapshot.card_json, {})
    mismatch = bool(old) and not _product_matches(old, nm_id)
    old = dict(old) if _product_matches(old, nm_id) else {}
    meta = old.pop("_crm_cache", {})
    meta = {k: v for k, v in meta.items() if isinstance(v, dict)} if isinstance(meta, dict) else {}
    prior_price = _json(snapshot.price_json, None)
    if (not _product_matches(prior_price, nm_id) or not _has_product_price(prior_price)
            or (mismatch and not any(key in prior_price for key in ("nm_id", "nmId", "nmID")))):
        prior_price = None
    now = utcnow()
    prior_at = _aware(snapshot.refreshed_at)

    def stamp(block, fields, present, *, unchanged=False):
        former = meta.get(block, {})
        previous_at = former.get("observed_at", prior_at.isoformat() if prior_at else None)
        return {"observed_at": (previous_at if fields or unchanged else now.isoformat()) if present else None,
                "stale": bool(fields), "retained_fields": fields}

    has_card = _product_matches(card, nm_id) and _has_card_data(card)
    if has_card:
        merged, retained = _card_fields(card, old)
    else:
        merged, retained = dict(old), ["*"] if _has_card_data(old) else []
    merged.setdefault("nm_id", nm_id)
    updated = {"product": stamp("product", retained, _has_card_data(merged))}
    quote = prior_price
    if price is _CATALOG_ONLY:
        # Content API pages have no price information and must never re-date a quote.
        if merged == old and not retained and not (meta.get("product") or {}).get("stale"):
            return False
        updated["price"] = meta.get("price") or stamp("price", [], bool(prior_price), unchanged=True)
        error = snapshot.last_error
    else:
        current = (_product_matches(price, nm_id) and _has_product_price(price)
                   and not _quote_incomplete(prior_price, price))
        quote = {**price, "nm_id": nm_id} if current else prior_price
        updated["price"] = stamp("price", ["*"] if quote and not current else [], bool(quote))
    old_state = (old, prior_price, snapshot.last_error, snapshot.source,
                 [meta.get(k, {}).get("retained_fields", []) for k in ("product", "price")])
    if price is not _CATALOG_ONLY or (prior_price is None and snapshot.price_json not in (None, "null")):
        snapshot.price_json = json.dumps(quote, ensure_ascii=False, default=str)
    snapshot.card_json = json.dumps({**merged, "_crm_cache": updated}, ensure_ascii=False, default=str)
    snapshot.source = "partial" if error or not has_card or any(v["stale"] for v in updated.values()) else "wb"
    snapshot.last_error = error
    snapshot.refreshed_at = now
    return old_state != (merged, quote, error, snapshot.source,
                         [updated[k].get("retained_fields", []) for k in ("product", "price")])


async def sync_catalog_cache(
    session: Session,
    settings: Settings,
    account_id: str,
    token: str,
) -> dict[str, Any]:
    """Fetch one Content API page per case cycle and checkpoint it atomically.

    A completed walk sleeps for 24 hours. An error keeps the previous cursor
    and backs off; 401/403 waits 24 hours so missing Content access cannot
    hammer WB every 30 seconds. No response body or token is persisted.
    """
    account = session.get(Account, account_id)
    if account is None or not account.enabled:
        return {"catalog": 0, "changed": False, "skipped": "account_disabled"}
    try:
        supplier_id = official_supplier_id(session, account_id)
        if not supplier_id or not check_account_binding(token, supplier_id):
            return {"catalog": 0, "changed": False, "skipped": "cabinet_unpaired"}
    except TokenIdentityError as exc:
        return {"catalog": 0, "changed": False, "error": str(exc)}

    state = _state(session, account_id, "catalog")
    if state.status in {"success", "unavailable"} and not _is_stale(state.last_sync_at, 24 * 60):
        return {"catalog": 0, "changed": False, "skipped": "fresh"}
    if state.status == "error" and not _source_is_stale(state, 15):
        return {"catalog": 0, "changed": False, "skipped": "backoff"}
    try:
        cursor = _catalog_cursor(state.cursor)
    except ValueError as exc:
        state.status = "error"
        state.last_error = str(exc)
        state.last_sync_at = utcnow()
        session.commit()
        return {"catalog": 0, "changed": False, "error": str(exc)}
    session.rollback()  # No SQLite read transaction while the Content API is pending.

    try:
        async with WBProductClient(token, settings.wb_content_api_base_url,
                                   settings.wb_prices_api_base_url, account_id=account_id) as client:
            page = await client.get_cards_page(cursor)
        next_cursor = (page.updated_at, page.nm_id) if page.cards else cursor
        if page.cards and next_cursor == cursor:
            raise ValueError("catalog_cursor_repeated")
        ids = [str(card["nmID"]) for card in page.cards]
        existing = {row.nm_id: row for row in session.scalars(select(ProductSnapshot).where(
            ProductSnapshot.account_id == account_id,
            ProductSnapshot.nm_id.in_(ids or ["__none__"]),
        )).all()}
        changed = False
        for raw in page.cards:
            nm_id = str(raw["nmID"])
            card = normalise_card({"cards": [raw]}, raw["nmID"])
            if card is None:
                raise ValueError("catalog_card_invalid")
            snapshot = existing.get(nm_id)
            if snapshot is None:
                snapshot = ProductSnapshot(account_id=account_id, nm_id=nm_id)
                session.add(snapshot)
                existing[nm_id] = snapshot
            if _store_product_parts(snapshot, card):
                changed = True
        state = _state(session, account_id, "catalog")
        if next_cursor is not None:
            state.cursor = json.dumps({"updatedAt": next_cursor[0], "nmID": next_cursor[1]})
        state.status = "running" if page.total == 100 else "success"
        state.last_sync_at = utcnow()
        state.last_success_at = state.last_sync_at
        state.last_result_count = len(page.cards)
        state.last_changed = changed
        state.last_error = None
        if changed:
            state.last_change_at = utcnow()
        session.commit()  # Card rows and the last processed cursor commit together.
        return {"catalog": len(page.cards), "changed": changed, "complete": state.status == "success"}
    except Exception as exc:
        session.rollback()
        state = _state(session, account_id, "catalog")
        safe = _safe_error(exc, token)
        state.status = "unavailable" if wb_http_status(safe) in (401, 403) else "error"
        state.last_sync_at = utcnow()
        state.last_error = safe
        session.commit()
        return {"catalog": 0, "changed": False, "error": safe}


async def sync_product_cache(
    session: Session,
    settings: Settings,
    account_id: str,
    token: str,
) -> dict[str, Any]:
    source_state = _state(session, account_id, "products")
    if wb_http_status(source_state.last_error) in (429, 401, 403) and not _source_is_stale(source_state, 1):
        session.rollback()
        return {"products": 0, "changed": False, "skipped": "backoff"}
    use_orm = any(isinstance(row, (Chat, ProductSnapshot))
                  for group in (session.identity_map.values(), session.new, session.deleted) for row in group)
    chat_query = select(Chat) if use_orm else select(Chat.article, Chat.product)
    chat_result = session.execute(
        chat_query
        .where(Chat.account_id == account_id, Chat.article.is_not(None), Chat.is_demo.is_(False))
        .order_by(Chat.updated_at.desc())
    )
    chats = (chat_result.scalars() if use_orm else chat_result).all()
    unique = {}
    for chat in chats:
        if chat.article and chat.article.isdigit():
            previous = unique.get(chat.article)
            if previous is None or (not _real_title(previous.product) and _real_title(chat.product)):
                unique[chat.article] = chat
    snapshot_query = (select(ProductSnapshot) if use_orm else
                      select(ProductSnapshot.nm_id, ProductSnapshot.refreshed_at, ProductSnapshot.last_error))
    snapshot_result = session.execute(snapshot_query.where(
        ProductSnapshot.account_id == account_id,
        ProductSnapshot.nm_id.in_(list(unique) or ["__none__"]),
    ))
    snapshots = {
        item.nm_id: item
        for item in (snapshot_result.scalars() if use_orm else snapshot_result)
    }
    candidate_chats = [
        chat for nm_id, chat in unique.items()
        if nm_id not in snapshots or _is_stale(
            snapshots[nm_id].refreshed_at,
            min(settings.product_cache_minutes, 10)
            if snapshots[nm_id].last_error
            else settings.product_cache_minutes,
        )
    ][:max(1, settings.case_sync_batch_size)]
    candidates = [{"nm_id": str(chat.article)} for chat in candidate_chats]
    session.rollback()  # не держим read-транзакцию SQLite во время сетевых ожиданий
    if not candidates:
        return {"products": 0, "changed": False}

    results: list[tuple[dict[str, Any], Any, Any]] = []
    async with WBProductClient(token, settings.wb_content_api_base_url, settings.wb_prices_api_base_url,
                               account_id=account_id) as client:
        for candidate in candidates:
            card_result, price_result = await asyncio.gather(
                client.get_card(int(candidate["nm_id"])),
                client.get_price(int(candidate["nm_id"])),
                return_exceptions=True,
            )
            results.append((candidate, card_result, price_result))

    changed = False
    failures = []
    for candidate, card_result, price_result in results:
        snapshot = session.scalar(
            select(ProductSnapshot).where(
                ProductSnapshot.account_id == account_id,
                ProductSnapshot.nm_id == candidate["nm_id"],
            )
        )
        if snapshot is None:
            snapshot = ProductSnapshot(account_id=account_id, nm_id=candidate["nm_id"])
            session.add(snapshot)
        errors = [_safe_error(item, token) for item in (card_result, price_result) if isinstance(item, Exception)]
        if any(isinstance(item, dict) and not _product_matches(item, snapshot.nm_id)
               for item in (card_result, price_result)):
            errors.append("Артикул в ответе WB не совпадает с запрошенным")
        failures.extend(errors)
        if _store_product_parts(snapshot, card_result, price_result, error=" · ".join(errors)[:1000] or None):
            changed = True
    sync_state = _state(session, account_id, "products")
    sync_state.last_sync_at = utcnow()
    sync_state.last_success_at = sync_state.last_sync_at
    sync_state.last_result_count = len(results)
    sync_state.last_changed = changed
    sync_state.status = "partial" if failures else "success"
    sync_state.last_error = next((item[:1000] for codes in ((429,), (401, 403))
                                  for item in failures if wb_http_status(item) in codes),
                                 failures[0][:1000] if failures else None)
    if changed:
        sync_state.last_change_at = utcnow()
    session.commit()
    return {"products": len(results), "changed": changed}


def explicitly_unpublished(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    status = " ".join(value.casefold().replace("_", " ").replace("-", " ").split())
    return status in {"unpublished", "removed from publication", "taken down", "снят с публикации", "снято с публикации"}


def review_status_details(raw: dict[str, Any], *, source: str = "official") -> dict[str, Any]:
    explicit = next((raw[key] for key in ("reviewStatus", "feedbackStatus", "status", "state") if raw.get(key) is not None), None)
    text = str(explicit or "").strip()
    lowered = text.casefold().replace("_", " ").replace("-", " ")
    code = "other" if text else "unknown"
    if any(word in lowered for word in ("user deleted", "deleted by user", "удален пользователем", "удалён пользователем")):
        code = "deleted_by_user"
    elif explicitly_unpublished(text):
        code = "unpublished"
    elif "complaint" in lowered and any(word in lowered for word in ("approved", "accepted")):
        code = "complaint_approved"
    elif any(word in lowered for word in ("excluded", "исключ")):
        code = "excluded"
    elif any(word in lowered for word in ("temporary hidden", "temporarily hidden", "скрыт", "hidden", "blocked")):
        code = "temporarily_hidden"
    elif any(word in lowered for word in ("visible", "published", "active", "wbru", "виден")):
        code = "visible"
    elif pick_nested(raw, ("isDeleted", "deletedByUser")) is True:
        code, text = "deleted_by_user", "deletedByUser=true"
    elif pick_nested(raw, ("complaintApproved", "isComplaintApproved")) is True:
        code, text = "complaint_approved", "complaintApproved=true"
    elif pick_nested(raw, ("isPublished", "visible")) is False:
        code, text = "temporarily_hidden", "isPublished=false"
    labels = {
        "visible": "Виден",
        "temporarily_hidden": "Временно скрыт",
        "deleted_by_user": "Удалён пользователем",
        "unpublished": "Снят с публикации",
        "excluded": "Исключён",
        "complaint_approved": "Жалоба одобрена",
        "other": "Статус не определён",
        "unknown": "Статус не определён",
    }
    return {
        "code": code,
        "label": labels[code],
        "raw": text or None,
        "source": source if code != "unknown" else None,
        "explicit": code != "unknown",
    }


def normalise_review_status(raw: dict[str, Any]) -> str:
    return review_status_details(raw)["label"]


def normalise_return_actions(raw: dict[str, Any]) -> list[dict[str, str]]:
    value = raw.get("actions")
    if not isinstance(value, list):
        return []
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in value:
        if isinstance(item, str):
            code = item.strip()
            label = code
        elif isinstance(item, dict):
            code_value = _pick(item, "action", "code", "id", "value")
            if code_value in (None, ""):
                continue
            code = str(code_value).strip()
            label = str(_pick(item, "title", "name", "label", "description", default=code)).strip()
        else:
            continue
        if not code or code in seen:
            continue
        seen.add(code)
        result.append({"code": code, "label": label or code})
    return result


def _return_fields(raw: dict[str, Any], *, archived: bool) -> dict[str, Any] | None:
    request_number = _pick(raw, "id", "claimId", "claimID", "claim_id", "requestNumber")
    if request_number in (None, ""):
        return None
    rid = pick_nested(raw, ("srid", "rid", "rId"))
    actions = normalise_return_actions(raw)
    explicit_status = _pick(raw, "status", "state", "claimStatus")
    status = str(explicit_status).strip() if explicit_status not in (None, "") else ""
    lowered = status.casefold().replace("_", " ").replace("-", " ")
    if actions and not archived:
        status = "Ожидает решения"
    elif any(word in lowered for word in ("approved", "accepted", "одобр")):
        status = "Одобрена"
    elif any(word in lowered for word in ("rejected", "declined", "отклон")):
        status = "Отклонена"
    elif any(word in lowered for word in ("pending", "waiting", "new", "ожида")):
        status = "Ожидает решения"
    elif not status:
        status = "Обработана" if archived else "Статус не передан"
    return {
        "request_number": str(request_number),
        "rid": str(rid) if rid not in (None, "") else None,
        "status": status,
    }


def _store_return_claims(session: Session, account_id: str, active: list[dict], archived: list[dict], read_started):
    # The archive was read last and may contain a decision made between the two reads.
    incoming = {}
    for page, is_archive in ((active, False), (archived, True)):
        for original in page:
            raw = {**original, "_crm_archive": is_archive}
            fields = _return_fields(raw, archived=is_archive)
            if fields:
                incoming[fields["request_number"]] = (raw, fields)

    numbers = list(incoming)
    changed = False
    for start in range(0, len(numbers), 500):
        batch = numbers[start:start + 500]
        existing = {row.request_number: row for row in session.scalars(select(ReturnSnapshot).where(
            ReturnSnapshot.account_id == account_id, ReturnSnapshot.request_number.in_(batch),
        ))}
        observations = {}
        for number in batch:
            raw, fields = incoming[number]
            snapshot = existing.get(number)
            is_new = snapshot is None
            if is_new:
                snapshot = ReturnSnapshot(account_id=account_id, request_number=number)
                session.add(snapshot)
            elif snapshot.source == "official" and snapshot.refreshed_at and _aware(snapshot.refreshed_at) > read_started:
                continue
            before = (snapshot.rid, snapshot.status, snapshot.raw_json, snapshot.read_only, snapshot.source)
            raw_json = official_return_json(snapshot, raw)
            snapshot.rid = fields["rid"] or snapshot.rid
            snapshot.status = fields["status"]
            snapshot.source = "official"
            snapshot.read_only = not bool(decision_options(raw, raw["_crm_archive"]))
            snapshot.raw_json = raw_json
            if is_new or before != (snapshot.rid, snapshot.status, raw_json, snapshot.read_only, snapshot.source):
                snapshot.refreshed_at = utcnow()
                changed = True
            if raw["_crm_archive"] and raw.get("id") == number:
                observations[number] = raw.get("status")
        if reconcile_return_attempts(session, account_id, observations, read_started):
            changed = True
    return len(numbers), changed


async def sync_return_cache(
    session: Session,
    settings: Settings,
    account_id: str,
    token: str,
) -> dict[str, Any]:
    sync_state = _state(session, account_id, "returns")
    basic = basic_wb_token(token)
    interval = max(60, settings.return_cache_minutes) if basic else settings.return_cache_minutes
    if not _source_is_stale(sync_state, interval):
        session.rollback()
        return {"returns": 0, "changed": False, "skipped": True}
    scan = read_scan(session, account_id) if basic else None
    session.rollback()
    read_started = utcnow()
    try:
        async with WBCaseClient(
            token, settings.wb_feedbacks_api_base_url, settings.wb_marketplace_api_base_url,
            settings.wb_returns_api_base_url,
        ) as client:
            # Keep the existing scan schedule. A verified GET must not reserve the shared PATCH slot for an hour.
            if cached_case_seller(account_id, token, settings, "return"):
                client.verify_case_quota(account_id, settings, "return", read_only=True)
            if basic:
                page, total = await client.return_claim_page(is_archive=scan["archive"], offset=scan["offset"])
                archived, active = (page, []) if scan["archive"] else ([], page)
            else:
                active = await client.list_return_claims(is_archive=False)
                archived = await client.list_return_claims(is_archive=True)
        loaded, changed = _store_return_claims(session, account_id, active, archived, read_started)
        complete = True
        if basic:
            complete, loaded = save_scan_page(session, account_id, scan, page, total, changed)
        else:
            # A token upgrade can finish an interrupted basic-token walk at once.
            previous = session.get(ReturnScanProgress, account_id)
            if previous:
                session.delete(previous)
    except Exception as exc:
        session.rollback()
        if isinstance(exc, IncompleteReturnList):
            previous = session.get(ReturnScanProgress, account_id)
            if previous:
                session.delete(previous)
        sync_state = _state(session, account_id, "returns")
        sync_state.last_sync_at = utcnow()
        sync_state.status = "error"
        sync_state.last_error = _safe_error(exc, token)
        session.commit()
        return {"returns": 0, "changed": False, "error": sync_state.last_error}

    sync_state = _state(session, account_id, "returns")
    sync_state.last_sync_at = utcnow()
    sync_state.last_result_count = loaded
    sync_state.last_changed = changed
    sync_state.status = "success" if complete else "running"
    sync_state.last_error = None
    if complete:
        sync_state.last_success_at = sync_state.last_sync_at
        if basic:
            sync_state.last_changed = scan["changed"]
    if changed:
        sync_state.last_change_at = utcnow()
    session.commit()
    result = {"returns": loaded, "changed": changed}
    if not complete:
        result["partial"] = True
    return result


def _historical_return_fields(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Выделяет только фактический возврат, не принимая продажу за заявку."""
    sale_id = _pick(raw, "saleID", "saleId", "sale_id")
    rid = _pick(raw, "srid", "rid", "rId")
    if sale_id in (None, "") or not isinstance(rid, str) or not rid or rid.strip() != rid:
        return None
    sale_id = str(sale_id).strip()
    # В официальном отчёте S — продажа, R — возврат. Другие операции не
    # подмешиваем, поскольку связь используется в карточке обращения.
    if not sale_id.upper().startswith("R"):
        return None
    amount, currency = _history_price(raw)
    return {
        "sale_id": sale_id,
        "rid": rid,
        "nm_id": str(_pick(raw, "nmId", "nmID", default="") or "") or None,
        "event_date": _datetime(_pick(raw, "date", "saleDate")),
        "last_change": _datetime(_pick(raw, "lastChangeDate", "date", "saleDate")),
        "amount": amount,
        "currency": currency,
    }


def _history_days(settings: Settings) -> int:
    return max(15, min(settings.return_history_days, 3650))


def _history_cursor_value(sync_state: SyncState, settings: Settings) -> str:
    cursor = (sync_state.cursor or "").strip()
    parts = cursor.split(":", 2)
    days = _history_days(settings)
    if len(parts) == 3 and parts[0] in {"next", "done"}:
        try:
            cursor_days = int(parts[1])
        except ValueError:
            cursor_days = 0
        if cursor_days >= days:
            return parts[2]
    return (utcnow() - timedelta(days=days)).isoformat(timespec="seconds")


async def sync_return_history_cache(
    session: Session,
    settings: Settings,
    account_id: str,
    token: str,
) -> dict[str, Any]:
    """Архивирует старые факты возврата из отчёта без блокировки интерфейса."""
    sync_state = _state(session, account_id, "return_history")
    continuing = bool((sync_state.cursor or "").startswith("next:"))
    if wb_http_status(sync_state.last_error) in (429, 401, 403) and not _source_is_stale(sync_state, 1):
        session.rollback()
        return {"return_history": 0, "changed": False, "skipped": "backoff"}
    if not continuing and not _source_is_stale(sync_state, settings.return_history_cache_minutes):
        session.rollback()
        return {"return_history": 0, "changed": False, "skipped": True}
    date_from = _history_cursor_value(sync_state, settings)
    session.rollback()
    request_started = utcnow()
    try:
        async with WBCaseClient(
            token,
            settings.wb_feedbacks_api_base_url,
            settings.wb_marketplace_api_base_url,
            settings.wb_returns_api_base_url,
            settings.wb_statistics_api_base_url,
        ) as client:
            rows = await client.list_sales(date_from=date_from)
        # The whole page must be usable before advancing the durable position.
        parsed: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        max_change: datetime | None = None
        for raw in rows:
            sale_id = _pick(raw, "saleID", "saleId", "sale_id")
            changed_at = _datetime(_pick(raw, "lastChangeDate", "date", "saleDate"))
            if not isinstance(sale_id, str) or not sale_id.strip() or changed_at is None:
                raise ValueError("В отчёте WB нет номера операции или даты изменения")
            if max_change is None or changed_at > max_change:
                max_change = changed_at
            if sale_id.strip().upper().startswith("R"):
                fields = _historical_return_fields(raw)
                if fields is None:
                    raise ValueError("В отчёте WB нет номера заказа для возврата")
                # WB can repeat an operation in either order. The snapshot
                # must follow the same latest change as the page cursor.
                prior = parsed.get(fields["sale_id"])
                if prior is None or changed_at >= prior[0]["last_change"]:
                    parsed[fields["sale_id"]] = (fields, raw)
        previous = _datetime(date_from)
        has_next = len(rows) >= 80_000
        if max_change and previous and (max_change < previous or (has_next and max_change == previous)):
            raise ValueError("WB повторил страницу отчёта продаж и возвратов")
    except Exception as exc:
        sync_state = _state(session, account_id, "return_history")
        sync_state.last_sync_at = utcnow()
        sync_state.status = "error"
        sync_state.last_error = _safe_error(exc, token)
        session.commit()
        return {"return_history": 0, "changed": False, "error": sync_state.last_error}

    existing = {
        item.sale_id: item
        for item in session.scalars(
            select(ReturnHistorySnapshot).where(
                ReturnHistorySnapshot.account_id == account_id,
                ReturnHistorySnapshot.sale_id.in_(list(parsed) or ["__none__"]),
            )
        ).all()
    }
    changed = False
    for sale_id, (fields, raw) in parsed.items():
        snapshot = existing.get(sale_id)
        is_new = snapshot is None
        if snapshot is not None:
            # Overlapping windows must not roll back a newer saved return.
            saved = _json(snapshot.raw_json, {})
            if isinstance(saved, dict):
                saved_at = _datetime(_pick(saved, "lastChangeDate", "date", "saleDate"))
                if saved_at is not None and saved_at > fields["last_change"]:
                    continue
        if snapshot is None:
            snapshot = ReturnHistorySnapshot(account_id=account_id, sale_id=sale_id, rid=fields["rid"])
            session.add(snapshot)
        raw_json = json.dumps(raw, ensure_ascii=False, default=str, sort_keys=True)
        before = (
            snapshot.rid,
            snapshot.nm_id,
            snapshot.event_date,
            snapshot.amount,
            snapshot.currency,
            snapshot.raw_json,
        )
        snapshot.rid = fields["rid"]
        snapshot.nm_id = fields["nm_id"]
        snapshot.event_date = fields["event_date"]
        snapshot.amount = fields["amount"]
        snapshot.currency = fields["currency"]
        snapshot.raw_json = raw_json
        after = (
            snapshot.rid,
            snapshot.nm_id,
            snapshot.event_date,
            snapshot.amount,
            snapshot.currency,
            snapshot.raw_json,
        )
        if is_new or before != after:
            snapshot.refreshed_at = utcnow()
            changed = True

    sync_state = _state(session, account_id, "return_history")
    sync_state.last_sync_at = utcnow()
    if not has_next:
        sync_state.last_success_at = sync_state.last_sync_at
    sync_state.last_result_count = len(parsed)
    sync_state.last_changed = changed
    sync_state.last_error = None
    # WB ограничивает крупный ответ примерно 80 000 строками. Продолжаем с
    # lastChangeDate следующей фоновой итерацией, не заставляя сотрудника ждать.
    boundary = (max_change or request_started).isoformat(timespec="microseconds")
    history_days = _history_days(settings)
    sync_state.cursor = (
        f"next:{history_days}:{boundary}" if has_next else f"done:{history_days}:{boundary}"
    )
    sync_state.status = "partial" if has_next else "success"
    if changed:
        sync_state.last_change_at = utcnow()
    session.commit()
    return {
        "return_history": len(parsed),
        "changed": changed,
        "continuing": has_next,
    }


def _update_linked_chat_status(session, review):
    """A stale order-to-chat pointer must not copy another buyer's review status."""
    from .return_links import order_chat_agrees
    from .review_details import _rid_values

    if not review.rid or _rid_values(review, review_raw(review.raw_json)) != {review.rid}:
        return False
    order = session.scalar(select(OrderSnapshot).where(
        OrderSnapshot.account_id == review.account_id, OrderSnapshot.rid == review.rid,
    ))
    if not order or not order.chat_id:
        return False
    chat = session.get(Chat, order.chat_id)
    if (not chat or chat.is_demo or not order_chat_agrees(chat, order, review.rid, review.nm_id)
            or chat.review_status == review.status):
        return False
    other = session.scalar(select(ReviewSnapshot.id).where(
        ReviewSnapshot.account_id == review.account_id, ReviewSnapshot.rid == review.rid,
        ReviewSnapshot.id != review.id,
    ).limit(1))
    if other is not None:
        return False
    chat.review_status = review.status
    return True


def _review_fields(raw: dict[str, Any]) -> dict[str, Any] | None:
    feedback_id = pick_nested(raw, ("feedbackID", "feedbackId", "feedback_id", "id"))
    if feedback_id in (None, ""):
        return None
    product = raw.get("productDetails") if isinstance(raw.get("productDetails"), dict) else {}
    text = review_text(raw, "text", "reviewText", "feedbackText")
    pros = review_text(raw, "pros", "advantages")
    cons = review_text(raw, "cons", "disadvantages")
    original_text = pick_nested(raw, ("originalReviewText", "initialReviewText", "originalFeedbackText"))
    original_pros = pick_nested(raw, ("originalPros", "initialPros"))
    original_cons = pick_nested(raw, ("originalCons", "initialCons"))
    rid = pick_nested(raw, ("srid", "rid", "rId"))
    nm_id = _pick(product, "nmId", "nmID", default=pick_nested(raw, ("nmId", "nmID")))
    status = review_status_details(raw, source="official")
    created_at = _datetime(_pick(raw, "createdDate", "createdAt", "date"))
    return {
        "feedback_id": str(feedback_id),
        "rid": str(rid) if rid not in (None, "") else None,
        "nm_id": str(nm_id) if nm_id not in (None, "") else None,
        "status": status["label"],
        "status_code": status["code"],
        "status_raw": status["raw"],
        "status_source": status["source"],
        "status_explicit": status["explicit"],
        "rating": _int(_pick(raw, "productValuation", "valuation", "rating")),
        "text": text,
        "pros": pros,
        "cons": cons,
        "original_text": str(original_text) if original_text not in (None, "") else None,
        "original_pros": str(original_pros) if original_pros not in (None, "") else None,
        "original_cons": str(original_cons) if original_cons not in (None, "") else None,
        "created_at": created_at.astimezone(timezone.utc) if created_at else None,
    }


async def sync_feedback_cache(
    session: Session,
    settings: Settings,
    account_id: str,
    token: str,
) -> dict[str, Any]:
    sync_state = session.scalar(select(SyncState).where(SyncState.account_id == account_id, SyncState.source == "feedbacks"))
    verified = verified_communication_reads(account_id, token, settings)
    minutes = list_refresh_minutes(sync_state, token, settings.feedback_cache_minutes, verified=verified)
    if sync_state is not None and not _source_is_stale(sync_state, minutes):
        session.rollback()
        return {"feedbacks": 0, "changed": False, "skipped": True}
    session.rollback()
    if not reserve_list_turn(session, account_id, "feedbacks", token, now=utcnow(),
                             freshness_minutes=settings.feedback_cache_minutes, verified=verified):
        return {"feedbacks": 0, "changed": False, "skipped": "quota"}
    basic = not verified and basic_wb_token(token)
    async with WBCaseClient(token, settings.wb_feedbacks_api_base_url, settings.wb_marketplace_api_base_url,
                            settings.wb_returns_api_base_url) as client:
        if verified:
            client.verify_communication_reads(account_id, settings)
        return await sync_feedback_pages(
            session, account_id, "feedbacks", client.list_feedback_page,
            lambda db, rows, answered: _apply_official_feedback_page(db, account_id, rows, answered),
            page_size=500 if verified or basic else 100, page_budget=8 if verified else 1 if basic else 4, now=utcnow,
        )


def _apply_official_feedback_page(session: Session, account_id: str, feedbacks: list[dict], answered: bool | None) -> bool:
    from .models import ReviewRatingAssessment
    from .negative_events import _observe

    rows = []
    for item in feedbacks:
        raw = {**item, LIST_FILTER_KEY: answered}
        fields = _review_fields(raw)
        if fields is not None:
            rows.append((raw, fields))
    if not rows:
        return False

    def batches(values):
        keys = list(dict.fromkeys(values))
        for start in range(0, len(keys), 400):
            yield keys[start:start + 400]

    # Only existing snapshots can have versions and rating history. Never load
    # their full historical texts just to check the hashes and first missing mark.
    reviews, facts, first_unrated, versions = {}, {}, {}, set()
    for keys in batches(fields["feedback_id"] for _, fields in rows):
        saved = session.scalars(select(ReviewSnapshot).where(
            ReviewSnapshot.account_id == account_id, ReviewSnapshot.feedback_id.in_(keys),
        )).all()
        if not saved:
            continue
        reviews.update((row.feedback_id, row) for row in saved)
        ids = [row.id for row in saved]
        facts.update((fact.review_id, fact) for fact in session.scalars(
            select(ReviewRatingAssessment).where(ReviewRatingAssessment.review_id.in_(ids))))
        for rid, digest, rating, stamp in session.execute(select(
            ReviewVersion.review_id, ReviewVersion.content_hash, ReviewVersion.rating, ReviewVersion.captured_at,
        ).where(ReviewVersion.review_id.in_(ids))):
            versions.add((rid, digest))
            if rating is None and (rid not in first_unrated or stamp < first_unrated[rid]):
                first_unrated[rid] = stamp

    new_keys = set()
    for _, fields in rows:
        key = fields["feedback_id"]
        if key not in reviews:
            reviews[key] = ReviewSnapshot(account_id=account_id, feedback_id=key)
            new_keys.add(key)
            session.add(reviews[key])
    if new_keys:
        session.flush()  # Assign all snapshot IDs before creating dependent rows.

    # Skip per-order queries for reviews with no linked chat. The usual ownership
    # and conflict checks still run for every candidate, including retained RIDs.
    linked = set()
    rids = {r.rid for r in reviews.values()} | {fields["rid"] for _, fields in rows}
    for keys in batches(rids - {None, ""}):
        linked.update(session.scalars(select(OrderSnapshot.rid).where(
            OrderSnapshot.account_id == account_id, OrderSnapshot.rid.in_(keys),
            OrderSnapshot.chat_id.is_not(None),
        )))

    changed = False
    seen, seen_links = set(), set()
    for raw, fields in rows:
        key = fields["feedback_id"]
        review = reviews[key]
        repeated = key in seen
        if repeated:
            session.flush()  # Preserve the earlier version and its observation time.
        seen.add(key)
        is_new_review = key in new_keys and not repeated
        previous_answer = answer_signature(review)
        before_review = (
            review.rid,
            review.nm_id,
            review.status,
            review.rating,
            review.current_text,
            review.current_pros,
            review.current_cons,
            previous_answer,
        )
        content_hash = hashlib.sha256(
            json.dumps(
                [fields["status_code"], fields["status_raw"], fields["rating"], fields["text"], fields["pros"], fields["cons"]],
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        if (review.id, content_hash) not in versions:
            versions.add((review.id, content_hash))
            session.add(
                ReviewVersion(
                    review_id=review.id,
                    content_hash=content_hash,
                    status=fields["status"],
                    status_raw=fields["status_raw"],
                    source="official",
                    rating=fields["rating"],
                    text=fields["text"],
                    pros=fields["pros"],
                    cons=fields["cons"],
                )
            )
            changed = True
        review.rid = fields["rid"] or review.rid
        review.nm_id = fields["nm_id"] or review.nm_id
        # Unknown never erases a previously confirmed explicit status.
        if fields["status_explicit"] or not review.status_explicit:
            review.status = fields["status"]
            review.status_code = fields["status_code"]
            review.status_raw = fields["status_raw"]
            review.status_source = fields["status_source"]
            review.status_explicit = fields["status_explicit"]
            review.status_observed_at = utcnow() if fields["status_explicit"] else review.status_observed_at
        if fields["rating"] is not None:
            review.rating = fields["rating"]
        review.original_text = fields["original_text"] or review.original_text or fields["text"]
        review.original_pros = fields["original_pros"] or review.original_pros or fields["pros"]
        review.original_cons = fields["original_cons"] or review.original_cons or fields["cons"]
        if fields["text"] is not None:
            review.current_text = fields["text"]
        if fields["pros"] is not None:
            review.current_pros = fields["pros"]
        if fields["cons"] is not None:
            review.current_cons = fields["cons"]
        answer = raw.get("answer")
        if isinstance(answer, dict) and has_text(answer.get("text")):
            review.seller_answer_text = answer["text"]
            answer_date = _datetime(_pick(answer, "updatedDate", "createdDate"))
            if answer_date is not None:
                review.seller_answer_updated_at = answer_date
        media = review_raw(review.media_json)
        if isinstance(raw.get("photoLinks"), list):
            media["photos"] = raw["photoLinks"]
        if isinstance(raw.get("video"), (dict, list, str)):
            media["video"] = raw["video"]
        review.media_json = json.dumps(media, ensure_ascii=False, default=str)
        review.review_created_at = fields["created_at"] or review.review_created_at
        review.raw_json = merge_official_review_raw(
            review.raw_json, raw, legacy_observed_at=review.last_seen_at, prior_answer_state=previous_answer[0],
        )
        review.last_seen_at = utcnow()
        if repeated:
            observe_rating(session, review, fields["rating"], review.last_seen_at)
        else:
            existing = facts.get(review.id)
            earlier = first_unrated.get(review.id)
            with session.no_autoflush:
                fact = _observe(session, review, existing, fields["rating"], review.last_seen_at,
                                earlier_unknown_rating=earlier is not None and _aware(earlier) < _aware(review.last_seen_at))
            if fact is not None and existing is None:
                session.add(fact)
        after_review = (
            review.rid,
            review.nm_id,
            review.status,
            review.rating,
            review.current_text,
            review.current_pros,
            review.current_cons,
            answer_signature(review),
        )
        if is_new_review or before_review != after_review:
            review.updated_at = utcnow()
            changed = True

        if review.rid in linked:
            if review.rid in seen_links:
                session.flush()  # Even with autoflush off, earlier RID conflicts must be visible.
            seen_links.add(review.rid)
            if _update_linked_chat_status(session, review):
                changed = True

    session.flush()
    return changed


async def sync_order_cache(
    session: Session,
    settings: Settings,
    account_id: str,
    token: str,
) -> dict[str, Any]:
    from .return_links import RID, identifiers
    from .wb_case_client import marketplace_id, scoped_marketplace_orders

    sync_state = _state(session, account_id, "orders")
    if not _source_is_stale(sync_state, settings.order_cache_minutes):
        session.rollback()
        return {"orders": 0, "changed": False, "skipped": True}
    cursor = marketplace_id(review_raw(sync_state.cursor).get("next"))
    known = {row.rid: row for row in session.execute(select(
        OrderSnapshot.id, OrderSnapshot.rid, OrderSnapshot.nm_id, OrderSnapshot.order_id,
    ).where(OrderSnapshot.account_id == account_id))}
    session.rollback()
    if not known:
        return {"orders": 0, "changed": False, "skipped": True}
    try:
        async with WBCaseClient(
            token,
            settings.wb_feedbacks_api_base_url,
            settings.wb_marketplace_api_base_url,
            settings.wb_returns_api_base_url,
        ) as client:
            orders = await client.list_active_orders(**({"start_next": int(cursor)} if cursor else {}))
            following = getattr(client, "orders_next", None)
            selected, partial = scoped_marketplace_orders(orders, known)
            ids = [int(order["id"]) for order in selected.values()]
            statuses = {}
            for index in range(0, len(ids), 1000):
                statuses.update(await client.order_statuses(ids[index:index + 1000]))
    except Exception as exc:
        sync_state = _state(session, account_id, "orders")
        sync_state.last_sync_at = utcnow()
        sync_state.status = "error"
        sync_state.last_error = _safe_error(exc, token)
        session.commit()
        return {"orders": 0, "changed": False, "error": sync_state.last_error}

    def content(row):
        return (row.order_id, row.status, row.sale_model, row.warehouse, row.office, row.source,
                row.nm_id, row.order_price, row.currency, _aware(row.order_date), review_raw(row.raw_json))

    changed = False
    matched = 0
    rows = {}
    keys = list(selected)
    for offset in range(0, len(keys), 500):
        query = select(OrderSnapshot).where(OrderSnapshot.account_id == account_id,
                                            OrderSnapshot.rid.in_(keys[offset:offset + 500]))
        rows.update((row.rid, row) for row in session.scalars(query.execution_options(populate_existing=True)))
    for rid, raw in selected.items():
        saved, snapshot = known[rid], rows.get(rid)
        # No DB transaction is held during the HTTP calls. Check the binding again.
        if not snapshot or (snapshot.id, snapshot.order_id, snapshot.nm_id) != (saved.id, saved.order_id, saved.nm_id):
            partial = True
            continue
        order_id = str(raw["id"])
        previous = content(snapshot)
        prior = review_raw(snapshot.raw_json) if snapshot.source == "marketplace" else {}
        old_order, old_status = review_raw(prior.get("order")), review_raw(prior.get("status"))
        if not (snapshot.order_id == marketplace_id(old_order.get("id")) == order_id
                and identifiers(old_order, RID) == {rid}
                and len(identifiers(old_order, ("nmId", "nmID", "nm_id"))
                        | identifiers(raw, ("nmId", "nmID", "nm_id"))
                        | ({snapshot.nm_id} if snapshot.nm_id else set())) <= 1):
            old_order, old_status = {}, {}
        def agrees(status_row, order_id=order_id, rid=rid, raw=raw, snapshot=snapshot):
            return (marketplace_id(status_row.get("id")) == order_id
                    and identifiers(status_row, ("id", "orderId", "orderID", "order_id")) == {order_id}
                    and not (identifiers(status_row, RID) - {rid})
                    and len(identifiers(status_row, ("nmId", "nmID", "nm_id"))
                            | identifiers(raw, ("nmId", "nmID", "nm_id"))
                            | ({snapshot.nm_id} if snapshot.nm_id else set())) <= 1)

        if not agrees(old_status):
            old_status = {}
        status_raw = statuses.get(order_id, {})
        if not agrees(status_raw) or not _pick(status_raw, "supplierStatus", "wbStatus", "status"):
            status_raw = old_status
            partial = True
        elif old_status:
            status_raw = {**old_status, **status_raw}
        status = _pick(status_raw, "supplierStatus", "wbStatus", "status")
        if old_order:
            raw = {**old_order, **raw}
        snapshot.order_id = order_id
        snapshot.nm_id = str(_pick(raw, "nmId", "nmID", "nm_id", default=snapshot.nm_id or "")) or None
        snapshot.order_price = _float(_pick(raw, "convertedPrice", "price"))
        code = _pick(raw, "currencyCode", "currency")
        snapshot.currency = str(code) if code not in ("", None) else None
        created_at = _datetime(_pick(raw, "createdAt", "date"))
        if created_at:
            snapshot.order_date = created_at.astimezone(timezone.utc)
        snapshot.status = str(status) if status not in (None, "") else None
        model = _pick(raw, "deliveryType", "supplyType", "saleModel")
        snapshot.sale_model = str(model) if model not in ("", None) else snapshot.sale_model
        snapshot.warehouse = str(_pick(raw, "warehouseName", "warehouseId", default="")) or None
        snapshot.office = str(_pick(raw, "officeName", "officeId", default="")) or None
        snapshot.raw_json = json.dumps({"order": raw, "status": status_raw}, ensure_ascii=False, default=str)
        snapshot.source = "marketplace"
        snapshot.last_error = None
        matched += 1
        snapshot_changed = previous != content(snapshot)
        if snapshot_changed:
            snapshot.refreshed_at = utcnow()
        changed = changed or snapshot_changed
    sync_state = _state(session, account_id, "orders")
    sync_state.last_sync_at = utcnow()
    partial = partial or following is not None
    sync_state.cursor = json.dumps({"next": following}) if following is not None else None
    if not partial:
        sync_state.last_success_at = sync_state.last_sync_at
    sync_state.last_result_count = matched
    sync_state.last_changed = changed
    sync_state.status = "partial" if partial else "success"
    sync_state.last_error = None
    if changed:
        sync_state.last_change_at = utcnow()
    session.commit()
    return {"orders": matched, "changed": changed, "partial": partial}


async def enrich_account_case_data(
    session: Session,
    settings: Settings,
    account_id: str,
    token: str,
) -> dict[str, Any]:
    local_orders = cache_order_batch(session, account_id, session.scalars(
        select(Chat).where(Chat.account_id == account_id, Chat.is_demo.is_(False))
    ))
    session.commit()
    if settings.demo_mode or not token:
        return {"status": "skipped", "changed": False, "local_orders": local_orders}
    await refresh_case_seller(session, settings, account_id, token)
    result: dict[str, Any] = {"status": "success", "changed": False, "local_orders": local_orders}
    from .review_link_sync import sync_review_links
    from .feedback_archive import sync_feedback_archive
    communication_workers = {
        "feedbacks": sync_feedback_cache,
        "feedback_links": sync_review_links,
        "questions": sync_question_cache,
        "feedback_archive": sync_feedback_archive,
    }
    communication_order = background_source_order(session, account_id, token)
    for name, worker in (
        ("returns", sync_return_cache),
        ("return_history", sync_return_history_cache),
        ("products", sync_product_cache),
        *((name, communication_workers[name]) for name in communication_order),
        ("orders", sync_order_cache),
        ("item_rating_api", sync_item_rating),
        ("order_feed_api", sync_order_feed),
        ("catalog", sync_catalog_cache),
    ):
        try:
            value = await worker(session, settings, account_id, token)
            result[name] = value
            result["changed"] = result["changed"] or bool(value.get("changed"))
            if value.get("error") or value.get("partial"):
                result["status"] = "partial"
        except Exception as exc:
            result[name] = record_source_failure(session, account_id, name, exc, token)
            result["status"] = "partial"
    return result


def account_data_revision(session: Session, account_id: str) -> str:
    # WB events may arrive late or share the exact timestamp of a prior message.
    newest_message = session.scalar(select(func.max(Message.id)).where(Message.account_id == account_id))
    report_revision_id = session.scalar(select(func.max(ManagerReportRevision.id)).where(
        ManagerReportRevision.account_id == account_id))
    chat_updated = session.scalar(select(func.max(Chat.updated_at)).where(Chat.account_id == account_id))
    product_updated = session.scalar(
        select(func.max(ProductSnapshot.refreshed_at)).where(ProductSnapshot.account_id == account_id)
    )
    order_updated = session.scalar(
        select(func.max(OrderSnapshot.refreshed_at)).where(OrderSnapshot.account_id == account_id)
    )
    review_updated = session.scalar(
        select(func.max(ReviewSnapshot.updated_at)).where(ReviewSnapshot.account_id == account_id)
    )
    return_updated = session.scalar(
        select(func.max(ReturnSnapshot.refreshed_at)).where(ReturnSnapshot.account_id == account_id)
    )
    return_history_updated = session.scalar(
        select(func.max(ReturnHistorySnapshot.refreshed_at)).where(ReturnHistorySnapshot.account_id == account_id)
    )
    return_state_updated = session.scalar(
        select(SyncState.last_sync_at).where(SyncState.account_id == account_id, SyncState.source == "returns")
    )
    return_history_state_updated = session.scalar(
        select(SyncState.last_sync_at).where(
            SyncState.account_id == account_id,
            SyncState.source == "return_history",
        )
    )
    timestamps = "|".join(value.isoformat() if value else "" for value in (
        chat_updated,
        product_updated,
        order_updated,
        session.scalar(select(func.max(SellerProductDetail.observed_at)).where(
            SellerProductDetail.account_id == account_id)),
        session.scalar(select(func.max(SellerProductFeedbackReport.observed_at)).where(
            SellerProductFeedbackReport.account_id == account_id)),
        session.scalar(select(func.max(SalesReportOperation.observed_at)).where(
            SalesReportOperation.account_id == account_id)),
        session.scalar(select(func.max(OfficialOrderFeedSnapshot.observed_at)).where(
            OfficialOrderFeedSnapshot.account_id == account_id)),
        review_updated,
        return_updated,
        return_history_updated,
        return_state_updated,
        return_history_state_updated,
    ))
    return f"{timestamps}|{newest_message or 0}|{report_revision_id or 0}"
