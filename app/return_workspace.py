"""Local claim journal. A sales-return fact is distinct from a buyer's claim."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from math import isfinite
import re

from sqlalchemy import func, or_, select, tuple_

from .case_services import _return_detail, normalise_return_actions
from .config import get_settings
from .customer_media import gallery
from .models import (
    Chat, ManagerReport, ManagerReportOperation, OfficialOrderFeedSnapshot,
    ReturnDeadlineChange, ReturnHistorySnapshot, ReturnSnapshot, ReviewSnapshot,
)
from .review_catalog import product_cards, product_cover, product_fields
from .review_details import _rid_values
from .review_f12 import review_raw
from .return_f12 import OPEN_CLAIM_STATES, explicit_auto_approve_at, return_display_raw, safe_return_media
from .return_links import MARKET_ID, confirmed_return_chats, matches_article as _matches_article, order_chat_agrees, resolved_claim_orders


CREATED = ("dt", "createdAt", "createdDate", "createDate", "created_at")
UPDATED = ("dtUpdate", "dt_update", "updatedAt", "updatedDate", "updated_at")
MOSCOW = timezone(timedelta(hours=3))
CLAIM_STATUS = {"0": "На рассмотрении", "1": "Отклонена", "2": "Одобрена"}
CLAIM_STATUS_DETAIL = {
    "0": "Заявка на рассмотрении", "1": "Товар остаётся у покупателя после отказа",
    "2": "Покупатель сдаёт товар в WB для утилизации", "5": "Товар остаётся у покупателя после одобрения",
    "8": "Товар вернётся в продажу после проверки WB", "10": "Товар возвращается продавцу",
}


def _scalar(raw, *names):
    value = _return_detail(raw, names)
    if type(value) in (str, int, float):
        return str(value).strip() or None
    return None


def _label(raw, *keys):
    value = _scalar(raw, *keys)
    return value if value and any(ch.isalpha() for ch in value) else None


def _date(raw, keys):
    for key in keys:
        value = _scalar(raw, key)
        if not value:
            continue
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.year <= 1:
            continue
        return value
    return None


def _claim_date(raw, original, keys, source):
    stamp = _date(raw, keys)
    if not stamp or source != "official" or len(stamp) <= 10:
        return stamp
    official = "dt_update" if keys == UPDATED else "dt"
    if stamp == _scalar(original, official):
        value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if value.tzinfo is None:
            return value.replace(tzinfo=MOSCOW).isoformat()
    return stamp


def _wb_sort_date(blob, number, rid, source):
    original = review_raw(blob)
    raw = return_display_raw(original, request_number=number, rid=rid)
    stamp = _claim_date(raw, original, UPDATED, source) or _claim_date(raw, original, CREATED, source)
    if not stamp:
        return None
    value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if value.tzinfo is None:
        # Seller timestamps without an offset can only be ordered by their reported wall clock.
        # On the same calendar day, exact instants come before these unqualified times.
        return f"{value.date().isoformat()} 0 {value.time().isoformat()}"
    try:
        local = value.astimezone(MOSCOW)
    except OverflowError:
        return None
    return f"{local.date().isoformat()} 1 {local.time().isoformat()}"


def _media(raw, keys, url_keys):
    links = []
    for key in keys:
        values = _return_detail(raw, (key,))
        for item in values if isinstance(values, list) else (values,):
            candidates = [item.get(name) for name in url_keys] if isinstance(item, dict) else [item]
            for candidate in candidates:
                url = safe_return_media(candidate)
                if url:
                    if url not in links:
                        links.append(url)
                    break
    return links


def _normalized_status(value):
    if not value or not isinstance(value, str):
        return None
    label = value.strip()
    lowered = label.casefold()
    if (not any(ch.isalpha() for ch in label) or lowered in {"unknown", "null", "none", "n/a", "неизвестно"}
            or lowered.startswith(("код wb", "статус не передан", "решение отправлено"))
            or re.match(r"^(статус|status|код)\s*[:=]?\s*\d", lowered)):
        return None
    return {"approved": "Одобрена", "accepted": "Одобрена", "одобрено": "Одобрена", "одобрена": "Одобрена",
            "declined": "Отклонена", "rejected": "Отклонена", "отклонена": "Отклонена", "отклонено": "Отклонена",
            "pending": "Ожидает решения", "waiting": "Ожидает решения"}.get(lowered, label)


SELLER_ARCHIVE_STATUS = {("1", "1"): "Отклонена", ("2", "10"): "Одобрена"}
SELLER_ARCHIVE_DETAIL = {("1", "1"): "Отказано", ("2", "10"): "Одобрено с возвратом продавцу"}
SELLER_ARCHIVE_REASON = {
    "10": "Брак",
    "18": "Брак: Товар пришел с проблемой",
    "19": "Брак: Сломался при использовании",
    "21": "Пришло не то или не всё: Не соответствует карточке товара",
    "22": "Пришло не то или не всё: Привезли не то, что заказывали",
    "25": "Повреждения, следы использования: И на товаре, и на упаковке",
}


def claim_status_label(snapshot, raw=None):
    raw = review_raw(snapshot.raw_json) if raw is None else raw
    title = _normalized_status(_label(raw, "statusName", "statusText", "statusLabel"))
    if snapshot.source == "official":
        code = _scalar(raw, "status")
        if code in CLAIM_STATUS:
            return CLAIM_STATUS[code]
        # Older imports inferred their display string from actions or archive membership.
        # Neither confirms a status when the source itself has no such value.
        return title or _normalized_status(_label(raw, "status", "state", "claimStatus"))
    verified = SELLER_ARCHIVE_STATUS.get((_scalar(raw, "status"), _scalar(raw, "statusEx")))
    return title or (verified if snapshot.source == "internal_archive" else None) or _normalized_status(_label(raw, "status", "state", "claimStatus")) or _normalized_status(snapshot.status)


def _currency(value):
    code = str(value or "").strip().upper()
    numeric = {"643": "RUB", "933": "BYN", "398": "KZT", "417": "KGS", "051": "AMD", "860": "UZS"}
    return numeric.get(code) or (code if re.fullmatch(r"[A-Z]{3}", code) else None)


def official_claim_price(raw):
    # The official schema identifies price as the discounted price charged to the buyer.
    # A Seller projection alone does not establish its unit or the official claim currency.
    currency = _currency(_scalar(raw, "currency_code"))
    try:
        value = float(_scalar(raw, "price"))
    except (TypeError, ValueError, OverflowError):
        return None, None
    return (value, currency) if currency and isfinite(value) and value >= 0 else (None, None)


def seller_claim_price(raw):
    # Seller UI verified 2026-12-07: price=1328, currencyCode=643 => 1328 RUB.
    # This is a claim value, not proof of payment.
    currency = {"643": "RUB", "933": "BYN", "051": "AMD"}.get(str(raw.get("currencyCode", "")).strip())
    if currency is None:
        return None, None
    raw_value = raw.get("price")
    if isinstance(raw_value, bool):
        return None, None
    try:
        value = float(raw_value)
    except (TypeError, ValueError, OverflowError):
        return None, None
    return (value, currency) if isfinite(value) and value > 0 else (None, None)


def _history(row):
    raw = review_raw(row.raw_json)
    currency = _scalar(raw, "currencyCode", "currency") if raw else row.currency
    return {"account_id": row.account_id, "sale_id": row.sale_id, "nm_id": row.nm_id,
            "amount": row.amount if row.amount is not None and isfinite(row.amount) else None, "currency": _currency(currency),
            "event_date": row.event_date.isoformat() if row.event_date else None}


def _order(row, official):
    if not row and not official:
        return None
    raw = review_raw(row.raw_json) if row else {}
    price = row.order_price if row and row.source == "chat" and row.order_price is not None and isfinite(row.order_price) else None
    currency = _currency((_scalar(raw, "priceCurrency", "currency") if raw else row.currency) if row else None)
    date = row.order_date.isoformat() if row and row.order_date else None
    return {"rid": row.rid if row else official.srid, "order_id": row.order_id if row else None,
            "status": (row.status if row else None) or (official.status if official else None),
            "order_date": date or (official.created_at_wb if official else None),
            "order_price": price if currency else None, "currency": currency if price is not None else None,
            "source": row.source if row else "order_feed_api"}


def _reports(db, numbers):
    result = defaultdict(list)
    report, operation = ManagerReport, ManagerReportOperation
    fields = (report.account_id, report.id, report.chat_id, report.report_date)
    query = select(*fields, report.return_request_number).where(
        tuple_(report.account_id, report.return_request_number).in_(numbers),
    ).union(select(*fields, operation.return_request_number).join_from(report, operation,
        (operation.report_id == report.id) & (operation.account_id == report.account_id)).where(
        tuple_(operation.account_id, operation.return_request_number).in_(numbers), operation.voided_at.is_(None),
    )).subquery()
    lookup = select(query).join(Chat, (Chat.id == query.c.chat_id) & (Chat.account_id == query.c.account_id))
    if not get_settings().demo_mode:
        lookup = lookup.where(Chat.is_demo.is_(False))
    for account, rid, chat, date, number in db.execute(lookup.order_by(query.c.report_date.desc(), query.c.id.desc())):
        result[account, number].append({"id": rid, "chat_id": chat, "account_id": account, "report_date": date.isoformat()})
    return result


def claim_covers(db, claims):
    resolved, _ = resolved_claim_orders(db, claims)
    cards = product_cards(db, ((row.account_id, article) for row, _, article, _ in resolved))
    for row, _, article, _ in resolved:
        cover = product_cover(row, article, cards.get((row.account_id, article), {}))
        if cover:
            yield row.id, *cover


def claim_items(db, claims):
    if not claims:
        return []
    resolved, orders = resolved_claim_orders(db, claims)
    rid_keys = {(row.account_id, rid) for row, _, _, rid in resolved if rid}
    official = {(order.account_id, order.srid): order for order in db.scalars(select(OfficialOrderFeedSnapshot).where(
        tuple_(OfficialOrderFeedSnapshot.account_id, OfficialOrderFeedSnapshot.srid).in_(rid_keys)))}
    reviews, history = defaultdict(list), defaultdict(list)
    for review in db.scalars(select(ReviewSnapshot).where(
        tuple_(ReviewSnapshot.account_id, ReviewSnapshot.rid).in_(rid_keys),
    ).order_by(ReviewSnapshot.id)):
        if _rid_values(review, review_raw(review.raw_json)) == {review.rid}:
            reviews[review.account_id, review.rid].append(review)
    for fact in db.scalars(select(ReturnHistorySnapshot).where(
        tuple_(ReturnHistorySnapshot.account_id, ReturnHistorySnapshot.rid).in_(rid_keys),
    ).order_by(ReturnHistorySnapshot.event_date.desc(), ReturnHistorySnapshot.id.desc())):
        history[fact.account_id, fact.rid].append(_history(fact))
    reports = _reports(db, {(row.account_id, row.request_number) for row in claims})
    cards = product_cards(db, ((row.account_id, article) for row, _, article, _ in resolved))
    chats = confirmed_return_chats(db, rid_keys, orders)
    result = []
    for row, raw, article, rid in resolved:
        key = (row.account_id, rid)
        feed = official.get(key)
        if feed and not _matches_article(article, feed.nm_id):
            feed = None
        local_order = orders.get(key)
        order = _order(local_order, feed)
        chat = chats.get(key)
        if chat and not order_chat_agrees(chat, local_order, rid, article):
            chat = None
        card = cards.get((row.account_id, article), {})
        if card.get("nm_id") is not None and str(card["nm_id"]) != article:
            card = {}
        product = product_fields({}, card)
        cover = product_cover(row, article, card)
        original = review_raw(row.raw_json)
        item = claim_fields(row, raw, original)
        price, currency = official_claim_price(original) if row.source == "official" else (None, None)
        price_source = "official_claim" if price is not None else None
        if price is None and row.source == "internal_archive":
            price, currency = seller_claim_price(original)
            if price is not None:
                price_source = "seller_claim"
        if price is None and order and order["order_price"] is not None:
            price, currency, price_source = order["order_price"], order["currency"], "linked_order"
        item.update({
            "nm_id": article, "product_name": _label(raw, "imtName", "imt_name", "productName", "product_name", "title") or product["product_name"],
            "supplier_article": _scalar(raw, "supplierArticle", "vendorCode", "supplier_article") or product["supplier_article"],
            "product_cover": f"/api/media/{row.account_id}/return/{row.id}/{cover[0]}" if cover else None,
            "product_photo_url": product["photo_url"], "chat_id": chat.id if chat else None, "order": order,
            "amount": price, "currency": currency, "amount_source": price_source,
            "reviews": [{"account_id": v.account_id, "feedback_id": v.feedback_id, "rating": v.rating}
                        for v in reviews[key] if _matches_article(article, v.nm_id)],
            "related_history": [fact for fact in history[key] if _matches_article(article, fact["nm_id"])],
            "reports": reports[row.account_id, row.request_number],
        })
        if not item["order_at"] and order:
            item["order_at"] = order["order_date"]
        result.append(item)
    return result


def _current_deadline(row, original, label, decision):
    if (row.source not in {"official", "internal"} or original.get("_crm_archive") is True
            or decision or original.get("_crm_local_decision") or row.status == "Решение отправлено"):
        return None
    if label and label.casefold() not in OPEN_CLAIM_STATES:
        return None
    seller = original.get("_crm_seller")
    if row.source == "internal" and isinstance(seller, dict):
        # Older projections retained optional fields across sparse captures.
        dates = seller.get("field_observed_at")
        legacy_current = (isinstance(dates, dict) and dates.get("autoApproveAt") is not None
                          and dates["autoApproveAt"] == seller.get("observed_at"))
        if seller.get("identity_conflict") or seller.get("archive") or seller.get("deadline_current", legacy_current) is not True:
            return None
    return explicit_auto_approve_at(original, row.request_number, row.rid)


def claim_media(raw):
    photos = _media(raw, ("photos", "photo", "images", "attachments"),
                    ("fullSizeUrl", "fullSize", "photoUrl", "url", "src", "path", "thumbUrl"))
    videos = _media(raw, ("videoPaths", "video_paths", "videos"), ("link", "videoUrl", "url", "src", "path"))
    return photos, videos


def claim_reason_label(row, raw, original):
    from .return_f12 import seller_return_fields
    seller = seller_return_fields(original, request_number=row.request_number, rid=row.rid)
    label = _label(raw, "userReason", "userReasonName", "reasonText", "reason", "user_reason")
    confirmed = row.source == "internal_archive" or "userReasonID" in seller
    return label or (SELLER_ARCHIVE_REASON.get(_scalar(raw, "userReasonID")) if confirmed else None)


def claim_fields(row, raw, original):
    photos, videos = claim_media(raw)
    label = claim_status_label(row, original)
    from .return_f12 import seller_return_fields
    seller = seller_return_fields(original, request_number=row.request_number, rid=row.rid)
    seller_delivery = row.source == "internal_archive" or (
        "delivery_dt" in seller and (not original.get("delivery_dt") or original.get("delivery_dt") == seller["delivery_dt"]))
    decision = _normalized_status(_label(raw, "decisionName", "decisionText", "decision_label"))
    if not decision and label in {"Одобрена", "Отклонена"}:
        decision = label
    return {
        "account_id": row.account_id, "request_number": row.request_number, "source": row.source,
        "status": label or "Статус не передан", "status_label": label, "decision_label": decision,
        "status_detail_label": (CLAIM_STATUS_DETAIL.get(_scalar(original, "status_ex")) if row.source == "official"
                                else SELLER_ARCHIVE_DETAIL.get((_scalar(original, "status"), _scalar(original, "statusEx")))
                                if row.source == "internal_archive" else None),
        "read_only": bool(row.read_only or row.source != "official"),
        "reason": claim_reason_label(row, raw, original),
        "reason_code": _scalar(raw, "userReasonID", "user_reason_id"),
        "wb_reason": _scalar(raw, "actionReason", "action_reason"),
        "comment": _scalar(raw, "userComment", "user_comment", "description", "claimText", "problemDescription"),
        "wb_comment": _scalar(raw, "wbComment", "wb_comment"), "claim_type": _scalar(raw, "claimType", "claim_type"),
        "status_code_raw": _scalar(raw, "status"), "status_ex": _scalar(raw, "statusEx", "status_ex"),
        "actions_raw": [action["code"] for action in normalise_return_actions(raw)],
        "size_name": _scalar(raw, "sizeName", "size_name"), "delivery_state_raw": _scalar(raw, "deliveryState", "delivery_state"),
        "dbs_state_raw": _scalar(raw, "dbsState", "dbs_state"), "delivery_at": None if seller_delivery else _date(raw, ("delivery_dt",)),
        "marketplace_order_id": _scalar(raw, *MARKET_ID), "raw_price": _scalar(raw, "price"),
        "currency_code": _scalar(raw, "currencyCode", "currency_code"),
        "created_at": _claim_date(raw, original, CREATED, row.source),
        "updated_at": _claim_date(raw, original, UPDATED, row.source),
        "order_at": _date(raw, ("orderDt", "order_dt", "orderDate", "orderedAt")),
        "buyout_at": _date(raw, ("buyoutDate", "buyDate", "buyout_dt")) or (_date(raw, ("delivery_dt",)) if seller_delivery else None),
        "auto_approve_at": _current_deadline(row, original, label, decision),
        "photos": photos, "videos": videos,
        "media_files": [item.view(row, "return") for item in gallery(photos, videos)],
        "observed_at": row.refreshed_at.isoformat() if row.refreshed_at else None,
    }


def _page(db, model, where, sort, page, size):
    total = db.scalar(select(func.count()).select_from(model).where(*where))
    offset = (page - 1) * size
    rows = db.scalars(select(model).where(*where).order_by(*sort).limit(size).offset(offset)).all() if offset < total else []
    return total, rows


def deadline_warning(db):
    row = db.scalar(select(ReturnDeadlineChange).order_by(ReturnDeadlineChange.id.desc()).limit(1))
    return {"minutes": row.minutes if row else None, "revision": row.id if row else 0}


def journal(db, accounts, q, page, page_size, history_page, history_size, number):
    claim, historic = ReturnSnapshot, ReturnHistorySnapshot
    conditions = [claim.account_id.in_(accounts)]
    history_conditions = [historic.account_id.in_(accounts)]
    connection = db.connection()
    if not connection.info.get("crm_return_workspace_functions"):
        driver = connection.connection.driver_connection
        driver.create_function("crm_claim_wb_time", 4, _wb_sort_date, deterministic=True)
        driver.create_function("crm_claim_fold", 1, lambda value: str(value or "").casefold(), deterministic=True)
        connection.info["crm_return_workspace_functions"] = True
    if number is not None:
        conditions.append(claim.request_number == number)
    elif q.strip():
        needle = q.strip().casefold()
        conditions.append(func.instr(func.crm_claim_fold(claim.request_number), needle) > 0)
        history_conditions.append(or_(func.instr(func.crm_claim_fold(historic.sale_id), needle) > 0,
                                      func.instr(func.crm_claim_fold(historic.nm_id), needle) > 0))
    wb_time = func.crm_claim_wb_time(claim.raw_json, claim.request_number, claim.rid, claim.source)
    total, rows = _page(db, claim, conditions, (wb_time.desc(), claim.id.desc()), page, page_size)
    items = claim_items(db, rows)
    if number is None:
        history_total, facts = _page(db, historic, history_conditions, (historic.event_date.desc(), historic.id.desc()),
                                     history_page, history_size)
        chats = confirmed_return_chats(db, {(row.account_id, row.rid) for row in facts if row.rid})
        history = []
        for row in facts:
            chat = chats.get((row.account_id, row.rid))
            confirmed = chat and order_chat_agrees(chat, None, row.rid, row.nm_id)
            history.append({**_history(row), "chat_id": chat.id if confirmed else None})
    else:
        # A deep link must never include unrelated history from the same cabinet.
        linked = items[0]["related_history"] if items else []
        history_total = len(linked)
        history = linked[(history_page - 1) * history_size:history_page * history_size]
    return {
        "items": items, "total": total, "shown": len(items), "page": page, "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size), "has_more": page * page_size < total,
        "requested_request_number": number, "history": history, "history_total": history_total,
        "history_page": history_page, "history_page_size": history_size,
        "history_pages": max(1, (history_total + history_size - 1) // history_size),
        "history_has_more": history_page * history_size < history_total,
        "scope": "Заявки и исторические факты возврата, уже сохранённые в CRM. Исторический факт не является заявкой для решения.",
    }
