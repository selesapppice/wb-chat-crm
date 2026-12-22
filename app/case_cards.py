"""Build the order drawer from locally stored data only."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    Chat, OfficialOrderFeedSnapshot, OrderSnapshot, ProductSnapshot, ReturnActionLog,
    ReturnHistorySnapshot, ReviewSnapshot, ReviewVersion, SyncState,
)
from .review_capability import saved_capability, saved_purchase_date
from .review_f12 import ANSWER_SOURCE_KEY, review_raw
from .review_details import review_details
from .return_decisions import decision_options
from .case_fields import (
    _aware, _datetime, _float, _good_card, _has_product_price, _history_price,
    _json, _pick, _product_matches, _real_title, _return_detail, fallback_product,
)


def _review_copy(text: str | None, pros: str | None, cons: str | None) -> str | None:
    parts = []
    if text:
        parts.append(text)
    if pros:
        parts.append(f"Достоинства: {pros}")
    if cons:
        parts.append(f"Недостатки: {cons}")
    return "\n\n".join(parts) or None


def demo_case_card(chat: Chat) -> dict[str, Any]:
    card = fallback_product(chat)
    demo_review = "Статус не определён"
    return {
        "source": "demo",
        "card": card,
        "chat_context": {
            "order_price": 2890,
            "currency": "RUB",
            "rid": f"demo-{chat.id}",
            "order_id": f"WB-{chat.id}",
            "order_date": chat.updated_at.isoformat() if chat.updated_at else None,
            "need_refund": False,
            "status": "В работе",
            "sale_model": "FBS",
            "warehouse": "Демонстрационный склад",
            "office": None,
        },
        "price": {
            "currency": "RUB",
            "discount": 15,
            "club_discount": None,
            "price": 3490,
            "discounted_price": 2966,
            "club_price": None,
            "sizes": [{"name": "Единый размер", "price": 3490, "discounted_price": 2966, "club_price": None}],
        },
        "case_context": {
            "return_id": None,
            "return_request_number": None,
            "return_status": None,
            "return_description": None,
            "return_created_at": None,
            "return_claim_created_at": None,
            "return_operations": [],
            "return_actions": [],
            "return_is_actionable": False,
            "return_notice": "В демонстрационном режиме заявки WB не загружаются.",
            "return_source": "Демонстрационные данные",
            "return_operation_id": None,
            "return_amount": None,
            "return_currency": None,
            "return_source_status": "demo",
            "review_status": demo_review,
            "review_rating": 5,
            "original_review": "Первая версия демонстрационного отзыва, сохранённая CRM.",
            "current_review": "Текущая версия демонстрационного отзыва.",
        },
        "review": {
            "status_code": "unknown", "status_label": demo_review, "status_raw": None,
            "status_source": "demo", "status_explicit": False, "observed_at": None,
            "first_saved_version": "Первая версия демонстрационного отзыва, сохранённая CRM.",
            "current_version": "Текущая версия демонстрационного отзыва.",
            "versions": [], "conflicts": [],
        },
        "return": {"source": "demo", "read_only": True},
        "order": {"sources": ["demo"], "field_freshness": {}, "blocks": {
            "chat_order": {"source": "demo", "observed_at": None},
            "product": {"source": "demo", "observed_at": None},
            "price": {"source": "demo", "observed_at": None},
        }},
        "freshness": {"product": None, "order": None, "review": None, "return": None},
        "warnings": ["Демонстрационные данные"],
        "diagnostics": {"cached": True, "network_requests": 0},
    }


def _chat_review(session: Session, account_id: str, rid: str | None, article=None):
    if not rid:
        return None, {}, []
    candidates = session.scalars(select(ReviewSnapshot).where(
        ReviewSnapshot.account_id == account_id, ReviewSnapshot.rid == rid,
    ).order_by(ReviewSnapshot.updated_at.desc(), ReviewSnapshot.id.desc())).all()
    details = review_details(session, candidates)
    candidates = [row for row in candidates if details[row.id]["rid"] == rid
                  and (not article or not row.nm_id or str(article) == row.nm_id)]
    if not candidates:
        return None, {}, []
    selected = candidates[0]
    detail = details[selected.id]
    if len(candidates) > 1:
        ids = [row.feedback_id for row in candidates]
        pair = {detail["first_version"].get("source_feedback_id"), detail["current_version"].get("source_feedback_id")}
        if set(ids) != pair:
            return None, {}, ids
        # The media URL includes the owning review. Do not reassign a parent's file to its child.
        files, seen = [], set()
        for member in sorted(candidates, key=lambda item: item.feedback_id != detail["first_version"].get("source_feedback_id")):
            for media in details[member.id].get("media_files", []):
                key = media.get("original_url") or media.get("url")
                if key and key not in seen:
                    files.append(media)
                    seen.add(key)
        detail = {**detail, "media_files": files}
    return selected, detail, []


def _chat_order(session, chat, good):
    from .return_links import RID, confirmed_return_chats, identifiers, order_chat_agrees

    rids = identifiers(good, RID)
    if len(rids) > 1:
        return None, None
    rid = next(iter(rids), None)
    bound = select(OrderSnapshot).where(OrderSnapshot.account_id == chat.account_id, OrderSnapshot.chat_id == chat.id)
    if rid:
        order = session.scalar(select(OrderSnapshot).where(OrderSnapshot.account_id == chat.account_id, OrderSnapshot.rid == rid))
        if (order is None or order.chat_id != chat.id) and session.scalar(bound.with_only_columns(OrderSnapshot.id).limit(1)) is not None:
            return None, None
    else:
        orders = list(session.scalars(bound.limit(2)))
        if len(orders) != 1:
            return None, None
        order = orders[0]
        rid = order.rid
    if not order_chat_agrees(chat, order, rid):
        return None, None
    if not order or not order.chat_id:
        key = (chat.account_id, rid)
        matched = confirmed_return_chats(session, {key}, {key: order} if order else {}).get(key)
        if not matched or matched.id != chat.id:
            return None, None
    return order, rid


def _purchase_fields(session, chat, good, order, rid):
    from .return_links import RID, identifiers, matches_article
    from .return_workspace import _currency

    amount = currency = ordered = delivery = None
    if rid:
        stored = review_raw(order.raw_json) if order else {}
        sources = [good] if identifiers(good, RID) == {rid} else []
        if order and order.source == "chat" and identifiers(stored, RID) == {rid}:
            sources.append(stored)
        for raw in sources:
            raw_price = _float(_pick(raw, "price", "salePrice"))
            raw_currency = _currency(_pick(raw, "priceCurrency", "currency"))
            if amount is None and raw_price is not None and isfinite(raw_price) and raw_price > 0 and raw_currency:
                amount, currency = raw_price, raw_currency
            stamp = _pick(raw, "date", "orderDate", "createdAt")
            parsed = _datetime(stamp)
            if parsed and parsed.year >= 2000:
                ordered = ordered or stamp
        # A Marketplace order price uses different units. Only its linked status response
        # names the WB order status; supplierStatus is the seller's processing status.
        if order and order.source == "marketplace":
            market, status = review_raw(stored.get("order")), review_raw(stored.get("status"))
            if (identifiers(market, RID) == {rid} and order.order_id
                    and str(market.get("id")) == order.order_id == str(status.get("id"))):
                value = status.get("wbStatus")
                if isinstance(value, str) and value.strip():
                    delivery = value.strip()
                ordered = ordered or market.get("createdAt") or market.get("date")
        if ordered is None and order and order.order_date and order.order_date.year >= 2000:
            ordered = order.order_date.isoformat()
        if ordered is None:
            official = session.scalar(select(OfficialOrderFeedSnapshot).where(
                OfficialOrderFeedSnapshot.account_id == chat.account_id, OfficialOrderFeedSnapshot.srid == rid))
            if official and matches_article(chat.article or (order.nm_id if order else None), official.nm_id):
                ordered = official.created_at_wb
    if type(ordered) in (float, int):
        parsed = _datetime(ordered)
        ordered = parsed.isoformat() if parsed else None
    return {"order_price": amount, "currency": currency, "order_date": ordered, "delivery_status": delivery}


def _order_return_operations(session: Session, account_id: str, rid: str | None, article: str | None):
    """Sales-report rows belong to the order, never to a particular claim."""
    from .analytics_calendar import business_day
    from .return_links import RID, identifiers

    if not rid or not rid.strip() or rid != rid.strip():
        return None, []
    rows = session.scalars(select(ReturnHistorySnapshot).where(
        ReturnHistorySnapshot.account_id == account_id,
        ReturnHistorySnapshot.rid == rid,
        ReturnHistorySnapshot.sale_id.ilike("R%"),
    ).order_by(ReturnHistorySnapshot.event_date.desc(), ReturnHistorySnapshot.refreshed_at.desc(),
               ReturnHistorySnapshot.id.desc()))
    first = None
    operations = []
    for row in rows:
        raw = review_raw(row.raw_json)
        # Old snapshots can have sparse JSON. Reject conflicting identifiers
        # even when the columns themselves matched the query.
        articles = identifiers(raw, ("nmId", "nmID", "nm_id"))
        articles.update(str(v) for v in (article, row.nm_id) if v)
        if (len(articles) > 1 or identifiers(raw, RID) - {rid}
                or identifiers(raw, ("saleID", "saleId", "sale_id")) - {row.sale_id}):
            continue
        stamp = _pick(raw, "date", "saleDate")
        if isinstance(stamp, str):
            day = business_day(stamp)
            parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if day else None
            date = parsed.isoformat() if parsed and parsed.tzinfo else day.isoformat() if day else None
        elif not stamp and "lastChangeDate" in raw:
            # Some earlier imports saved the revision date as the event date.
            date = None
        else:
            date = _aware(row.event_date).isoformat() if row.event_date else None
        # Legacy columns could contain seller proceeds or a defaulted currency.
        amount, currency = _history_price(raw)
        operations.append({"id": row.sale_id, "date": date, "amount": amount, "currency": currency})
        if first is None:
            first = row
    return first, operations


def _review_payload(session, chat, rid, review, detail, candidates):
    first = detail.get("first_version", {})
    current = detail.get("current_version", {})
    first_text = _review_copy(first.get("text"), first.get("pros"), first.get("cons"))
    current_text = _review_copy(current.get("text"), current.get("pros"), current.get("cons"))
    review_versions = []
    if review:
        review_versions = session.scalars(
            select(ReviewVersion)
            .where(ReviewVersion.review_id == review.id)
            .order_by(ReviewVersion.captured_at.asc())
        ).all()
    latest_status_by_source: dict[str, ReviewVersion] = {}
    for version in review_versions:
        if version.status and version.status != "Статус не определён":
            latest_status_by_source[version.source] = version
    status_values = {item.status for item in latest_status_by_source.values()}
    review_conflicts = []
    if len(status_values) > 1:
        review_conflicts = [
            {
                "source": source,
                "status": item.status,
                "status_raw": item.status_raw,
                "observed_at": item.captured_at.isoformat(),
            }
            for source, item in sorted(latest_status_by_source.items())
        ]
    confirmed_review_status = bool(review and review.status_explicit)
    review_status_label = review.status if confirmed_review_status and review.status and review.status.strip().casefold() not in {"none", "null", "unknown"} else "Статус не определён"
    from .fg_analytics import _published

    published = _published(review_raw(review.raw_json), review) if review else None
    answer_state = detail.get("answer_state", "unknown")
    current_answer = None
    previous_answer = None
    if review:
        answer_raw = review_raw(review.raw_json)
        source = answer_raw.get(ANSWER_SOURCE_KEY)
        if source is None and answer_raw.get("_official_source") == "wb_feedback_api":
            source = "official"
        if detail.get("previous_seller_answer"):
            previous_answer = {
                "text": detail["previous_seller_answer"], "status": review.seller_answer_status,
                "updated_at": detail["previous_seller_answer_updated_at"], "source": source,
            }
        if answer_state == "answered":
            current_answer = {
                "text": detail.get("seller_answer"),
                "status": review.seller_answer_status if not previous_answer else None,
                "updated_at": detail.get("seller_answer_updated_at"),
                "source": source if not previous_answer else None,
            }
    review_lookup = None
    if not review and not candidates:
        feedback_state = session.scalar(select(SyncState.status).where(
            SyncState.account_id == chat.account_id, SyncState.source == "feedbacks"))
        review_lookup = "unbound" if not rid else (
            "unavailable" if feedback_state == "error" else "partial" if feedback_state == "partial" else "no_saved_match" if feedback_state == "success" else "loading")
    return {
        "lookup": review_lookup,
        "feedback_id": review.feedback_id if review else None,
        "published_at": published.isoformat() if published else None,
        "supplement_capability": saved_capability(
            session, chat.account_id, rid, review.feedback_id if review else None),
        "feedback_role": detail.get("feedback_role"),
        "complaint_status_raw": detail.get("complaint_status_raw"),
        "rating_exclusion_raw": detail.get("rating_exclusion_raw"),
        "candidate_feedback_ids": candidates,
        "version_details": {"first_version": first, "current_version": current} if review else None,
        "status_code": review.status_code if confirmed_review_status else "unknown",
        "status_label": review_status_label,
        "status_raw": review.status_raw if confirmed_review_status else None,
        "status_source": review.status_source if confirmed_review_status else None,
        "status_explicit": bool(review.status_explicit) if review else False,
        "observed_at": review.status_observed_at.isoformat() if confirmed_review_status and review.status_observed_at else None,
        "first_saved_version": first_text,
        "current_version": current_text,
        "versions": [{
            "source": item.source,
            "observed_at": item.captured_at.isoformat(),
            "status": item.status,
            "status_raw": item.status_raw,
            "rating": item.rating,
            "text": _review_copy(item.text, item.pros, item.cons),
        } for item in review_versions],
        "conflicts": review_conflicts,
        "media": detail.get("media", {}),
        "media_files": detail.get("media_files", []),
        "answer_state": answer_state,
        "seller_answer": current_answer,
        "previous_seller_answer": previous_answer,
    }


@dataclass
class _CaseReturns:
    summary: dict[str, Any]
    context: dict[str, Any]
    dates_by_kind: dict[str, set[str]]
    refreshed_at: str | None


def _claim_dates(claims, return_snapshot, return_fields):
    from .return_workspace import CREATED, _claim_date, claim_fields
    from .return_f12 import return_display_raw

    claim_dates = []
    dates_by_kind = {"order_at": set(), "delivery_at": set()}
    for claim in claims:
        if claim is return_snapshot:
            stamp = return_fields.get("created_at")
            fields_for_order = return_fields
        else:
            original_claim = review_raw(claim.raw_json)
            display = return_display_raw(original_claim, request_number=claim.request_number, rid=claim.rid)
            stamp = _claim_date(display, original_claim, CREATED, claim.source)
            fields_for_order = claim_fields(claim, display, original_claim)
        for key, values in dates_by_kind.items():
            value = fields_for_order.get(key)
            if value and _datetime(value):
                values.add(value)
        claim_dates.append({"request_number": claim.request_number, "created_at": stamp})
    return claim_dates, dates_by_kind


def _return_notice(rid, return_snapshot, claims, return_history, successful_action, return_state, return_history_state):
    if return_snapshot:
        return "Решение уже отправлено из CRM." if successful_action else None
    elif claims:
        return "С заказом связано несколько заявок. Выберите нужную по номеру."
    elif return_history:
        return (
            "В отчёте WB есть возврат по заказу. Связанной заявки в загруженных данных нет."
        )
    elif not rid:
        return "Не удалось однозначно определить заказ этого чата. По одному артикулу CRM не связывает заявки с покупателем."
    elif return_state and return_state.status == "error":
        return f"Источник возвратов недоступен: {return_state.last_error}"
    elif return_state and return_state.status == "success":
        if return_history_state and return_history_state.status == "error":
            return (
                "За последние 14 дней заявка не найдена. Исторический отчёт недоступен: "
                f"{return_history_state.last_error}"
            )
        elif return_history_state and return_history_state.status in {"success", "partial"}:
            return (
                "В сохранённых заявках и операциях возврата нет совпадения с этим заказом."
            )
        else:
            return "За последние 14 дней заявка не найдена; исторический отчёт загружается в фоне."
    else:
        return "Заявки на возврат загружаются в фоне."


def _case_returns(session, chat, order, rid, article, return_number) -> _CaseReturns:
    from .return_links import return_claims_for_chat
    from .return_workspace import claim_fields, deadline_warning, official_claim_price, seller_claim_price
    from .return_f12 import return_display_raw

    claims = return_claims_for_chat(session, chat, order, rid)
    if return_number:
        return_snapshot = next((claim for claim in claims if claim.request_number == return_number), None)
    else:
        return_snapshot = claims[0] if len(claims) == 1 else None
    first_event, return_operations = _order_return_operations(session, chat.account_id, rid, article)
    # The original single-event fields are the fallback when no claim is known.
    return_history = first_event if not claims else None
    history_price = return_operations[0]["amount"] if return_history else None
    history_currency = return_operations[0]["currency"] if return_history else None
    return_state = session.scalar(
        select(SyncState).where(SyncState.account_id == chat.account_id, SyncState.source == "returns")
    )
    return_history_state = session.scalar(
        select(SyncState).where(SyncState.account_id == chat.account_id, SyncState.source == "return_history")
    )
    return_raw = _json(return_snapshot.raw_json, {}) if return_snapshot else {}
    if not isinstance(return_raw, dict):
        return_raw = {}
    return_actions = decision_options(return_raw, return_raw.get("_crm_archive") is True)
    if return_snapshot and (return_snapshot.read_only or return_snapshot.source != "official"):
        return_actions = []
    successful_action = None
    if return_snapshot:
        successful_action = session.scalar(
            select(ReturnActionLog)
            .where(
                ReturnActionLog.return_snapshot_id == return_snapshot.id,
                ReturnActionLog.status.in_(("success", "verified", "accepted_unverified")),
            )
            .order_by(ReturnActionLog.completed_at.desc())
        )
    if successful_action:
        return_actions = []
    return_fields: dict = {}
    claim_price, claim_currency = None, None
    if return_snapshot:
        original = return_raw
        return_raw = return_display_raw(original, request_number=return_snapshot.request_number, rid=return_snapshot.rid)
        return_fields = claim_fields(return_snapshot, return_raw, original)
        if return_snapshot.source == "official":
            claim_price, claim_currency = official_claim_price(original)
        elif return_snapshot.source == "internal_archive":
            claim_price, claim_currency = seller_claim_price(original)
    claim_dates, dates_by_kind = _claim_dates(claims, return_snapshot, return_fields)
    return_description = _return_detail(
        return_raw,
        ("userComment", "user_comment", "description", "claimText", "comment", "text", "problemDescription", "reason"),
    )
    return_created_at = _return_detail(
        return_raw,
        ("createdAt", "created_at", "createdDate", "createDate", "date", "dt"),
    )
    return_nm_id = _return_detail(return_raw, ("nmId", "nmID", "nm_id"))
    return_photos = _return_detail(return_raw, ("photos", "photo", "images", "attachments"))
    if not isinstance(return_photos, list):
        return_photos = []
    return_videos = _return_detail(return_raw, ("videoPaths", "video_paths", "videos"))
    if not isinstance(return_videos, list):
        return_videos = []
    notice = _return_notice(rid, return_snapshot, claims, return_history, successful_action, return_state, return_history_state)
    summary = {
        "linked_numbers": [claim.request_number for claim in claims],
        "linked_claims": claim_dates,
        "deadline_warning": deadline_warning(session) if return_fields.get("auto_approve_at") else None,
        "source": return_snapshot.source if return_snapshot else ("report" if return_history else None),
        "read_only": bool(return_snapshot.read_only) if return_snapshot else True,
    }
    context = {
        "return_id": return_snapshot.request_number if return_snapshot else None,
        "return_request_number": return_snapshot.request_number if return_snapshot else None,
        "return_status": (
            return_fields.get("status_label") if return_snapshot else (
                "Возврат зафиксирован в отчёте WB" if return_history else None
            )
        ),
        "return_description": str(return_description) if return_description not in (None, "") else None,
        "return_details": {key: return_fields.get(key) for key in (
            "status_detail_label", "reason", "comment", "decision_label", "created_at", "updated_at",
            "order_at", "buyout_at", "delivery_at", "size_name", "auto_approve_at",
        )} if return_fields else {},
        "return_claim_price": claim_price,
        "return_claim_currency": claim_currency,
        "return_claim_created_at": return_fields.get("created_at"),
        "return_operations": return_operations,
        "return_created_at": str(return_created_at) if return_created_at not in (None, "") else (
            return_history.event_date.isoformat() if return_history and return_history.event_date else None
        ),
        "return_nm_id": str(return_nm_id) if return_nm_id not in (None, "") else (
            return_history.nm_id if return_history else None
        ),
        "return_photos": [str(item) if not isinstance(item, dict) else item for item in return_photos[:20]],
        "return_videos": [str(item) if not isinstance(item, dict) else item for item in return_videos[:20]],
        "return_media_files": return_fields.get("media_files", []),
        "return_action_reason": _return_detail(return_raw, ("actionReason", "action_reason")),
        "return_reason_code": _return_detail(return_raw, ("userReasonID", "user_reason_id")),
        "return_wb_comment": _return_detail(return_raw, ("wbComment", "wb_comment")),
        "return_claim_type": _return_detail(return_raw, ("claimType",)),
        "return_status_ex": _return_detail(return_raw, ("statusEx",)),
        "return_updated_at": _return_detail(return_raw, ("dtUpdate", "dt_update")),
        "return_order_date": _return_detail(return_raw, ("orderDt", "order_dt")),
        "return_marketplace_order_id": _return_detail(return_raw, ("marketplaceOrderID",)),
        "return_raw_price": _return_detail(return_raw, ("price",)),
        "return_currency_code": _return_detail(return_raw, ("currencyCode", "currency_code")),
        "return_actions": return_actions,
        "return_is_actionable": bool(
            return_snapshot and return_snapshot.source == "official" and not return_snapshot.read_only
            and return_actions and not successful_action
        ),
        "return_notice": notice,
        "return_source": (
            "Внутренний архив кабинета" if return_snapshot and return_snapshot.source == "internal_archive" else
            "Кабинет WB (только просмотр)" if return_snapshot and return_snapshot.source == "internal" else
            "Заявки покупателей WB" if return_snapshot else (
            "Отчёт продаж и возвратов WB" if return_history else None
            )
        ),
        "return_operation_id": return_history.sale_id if return_history else None,
        "return_amount": history_price,
        "return_currency": history_currency,
        "return_source_status": return_state.status if return_state else "pending",
        "return_history_source_status": return_history_state.status if return_history_state else "pending",
        "return_synced_at": return_state.last_sync_at.isoformat() if return_state and return_state.last_sync_at else None,
    }
    source = return_snapshot or return_history
    return _CaseReturns(summary, context, dates_by_kind, _aware(source.refreshed_at).isoformat() if source else None)


def _fill_from_review(card, review, rid, article):
    from .return_links import identifiers

    from_review = []
    review_order = {}
    if review and rid and review.rid == rid and article and str(review.nm_id) == article:
        raw_review = review_raw(review.raw_json)
        product_details = review_raw(raw_review.get("productDetails"))
        if identifiers(product_details, ("nmID", "nmId", "nm_id")) == {article}:
            for key, field in (("title", "productName"), ("vendor_code", "supplierArticle"),
                               ("brand", "brandName"), ("subject", "subjectName")):
                value = _real_title(product_details.get(field))
                if value and not card.get(key):
                    card[key] = value
                    from_review.append(key)
            # A review describes the last order, not necessarily the original purchase date.
            status = {"buyout": "Выкуплен", "returned": "Возвращён", "rejected": "Отказ"}.get(
                str(raw_review.get("orderStatus")))
            stamp = raw_review.get("lastOrderCreatedAt")
            review_order = {"status": status, "last_order_date": stamp if isinstance(stamp, str)
                            and not stamp.startswith("0001-") and _datetime(stamp) else None}
    return from_review, review_order


def _fill_from_seller(card, product_feedback, seller_product, article):
    from_seller = []
    if product_feedback:
        photo = product_feedback.get("main_photo")
        if photo and not card.get("photo_url") and f"/{article}/images/" in photo:
            card["photo_url"] = photo
            from_seller.append("photo_url")
        for field in ("title", "vendor_code", "brand", "subject"):
            value = _real_title(product_feedback.get(field))
            if value and not card.get(field):
                card[field] = value
                from_seller.append(field)
    for source in ("detail", "catalog", "prices"):
        values = (seller_product or {}).get(source) or {}
        for key, field in (("title", "title"), ("vendor_code", "vendorCode"), ("brand", "brand"), ("subject", "subject")):
            value = _real_title(values.get(field))
            if value and not card.get(key):
                card[key] = value
                from_seller.append(key)
    full_card = (seller_product or {}).get("detail") or {}
    if full_card.get("description") and not card.get("description"):
        card["description"] = full_card["description"]
        from_seller.append("description")
    if full_card.get("characteristics") and not card.get("characteristics"):
        card["characteristics"] = full_card["characteristics"]
        from_seller.append("characteristics")
    dimensions = dict(card.get("dimensions") or {})
    for key, raw_key in (("length", "length"), ("width", "width"), ("height", "height"), ("weight", "weightBrutto")):
        value = (full_card.get("dimensions") or {}).get(raw_key)
        if dimensions.get(key) is None and value is not None:
            dimensions[key] = value
            from_seller.append("dimensions." + key)
    card["dimensions"] = dimensions
    return from_seller


def _complete_order(session, chat, good, order, order_context, returns: _CaseReturns, sales_facts):
    from .return_links import RID, identifiers

    rid = order_context["rid"]
    article = order_context["nm_id"]
    dates_by_kind = returns.dates_by_kind
    return_operations = returns.context["return_operations"]
    date_sources = {}
    if rid:
        if not order_context["order_date"] and len(dates_by_kind["order_at"]) == 1:
            order_context["order_date"] = next(iter(dates_by_kind["order_at"]))
            date_sources["order_date"] = "claim"
        events = []
        if identifiers(good, RID) == {rid}:
            events.append(good)
        if order and order.source == "marketplace":
            stored_order = review_raw(order.raw_json)
            market = review_raw(stored_order.get("order"))
            status_raw = review_raw(stored_order.get("status"))
            if (order.order_id and identifiers(market, RID) == {rid}
                    and str(market.get("id")) == order.order_id
                    and not (identifiers(market, ("nmId", "nmID")) - {article})):
                events.append(market)
                if str(status_raw.get("id")) == order.order_id:
                    events.append(status_raw)
        for key, aliases in (("delivered_at", ("deliveredAt", "deliveredDate")),
                             ("cancelled_at", ("cancelDate", "cancelledAt", "canceledAt")),
                             ("returned_at", ("returnedAt", "returnDate"))):
            values = {event.get(k) for event in events for k in aliases
                      if isinstance(event.get(k), str) and not event[k].startswith("0001-") and _datetime(event[k])}
            if len(values) == 1:
                order_context[key] = values.pop()
        if not order_context.get("delivered_at") and len(dates_by_kind["delivery_at"]) == 1:
            order_context["delivery_from_claim"] = next(iter(dates_by_kind["delivery_at"]))
        order_context["operation_dates"] = [item["date"] for item in return_operations if item["date"]]
    if not order_context["order_date"] and sales_facts.get("order_date"):
        order_context["order_date"] = sales_facts["order_date"]
        date_sources["order_date"] = "sales_report"
    if not order_context["order_date"] and rid:
        review_date = saved_purchase_date(session, chat.account_id, rid)
        if review_date:
            order_context["order_date"] = review_date
            date_sources["order_date"] = "review_response"
    if not order_context["warehouse"] and sales_facts.get("warehouse"):
        order_context["warehouse"] = sales_facts["warehouse"]
        order_context["warehouse_source"] = "sales_report"
    order_context["date_sources"] = date_sources


def _case_warnings(session, chat, rid, product):
    warnings: list[str] = []
    if not rid:
        warnings.append("WB не передал rid заказа в этом чате")
    if product is None:
        product_state = session.scalar(select(SyncState).where(SyncState.account_id == chat.account_id, SyncState.source == "products"))
        warnings.append("Не удалось загрузить карточку товара" if product_state and product_state.status == "error" else "Карточка товара ещё загружается в фоне")
    elif product.last_error:
        warnings.append(product.last_error)
    return warnings


def case_card_payload(session: Session, chat: Chat, *, demo: bool = False, return_number: str | None = None) -> dict[str, Any]:
    if demo or chat.is_demo:
        return demo_case_card(chat)

    good = _good_card(chat)
    order, rid = _chat_order(session, chat, good)
    from .return_links import identifiers

    articles = identifiers(good, ("nmID", "nmId", "nm_id"))
    if chat.article:
        articles.add(chat.article)
    article = next(iter(articles)) if len(articles) == 1 else None
    article = article or (order.nm_id if order and len(articles) < 2 else None)
    product = None
    if article:
        product = session.scalar(
            select(ProductSnapshot).where(
                ProductSnapshot.account_id == chat.account_id,
                ProductSnapshot.nm_id == article,
            )
        )
    article = article or (order.nm_id if order else None)
    review, detail, candidates = _chat_review(session, chat.account_id, rid, article)
    returns = _case_returns(session, chat, order, rid, article, return_number)

    card = _json(product.card_json, {}) if product else {}
    if not isinstance(card, dict) or (identifiers(card, ("nm_id", "nmID", "nmId")) - {article}):
        card = {}
    catalog_title = _real_title(card.get("title"))
    chat_title = (_real_title(good.get("name")) or _real_title(chat.product)) if len(articles) < 2 else None
    card = {**fallback_product(chat), **card, "title": catalog_title or chat_title,
            "vendor_code": card.get("vendor_code") or chat.seller_article}
    if article and not card.get("nm_id"):
        card["nm_id"] = article
    from_review, review_order = _fill_from_review(card, review, rid, article)
    if len(articles) > 1:
        card["title"] = card["nm_id"] = card["vendor_code"] = None
    from .product_feedback_report import product_feedback_for
    product_feedback = product_feedback_for(session, chat.account_id, article) if len(articles) == 1 else None
    from .seller_product_details import seller_product_for
    seller_product = seller_product_for(session, chat.account_id, article) if len(articles) == 1 else None
    from_seller = _fill_from_seller(card, product_feedback, seller_product, article)
    from .sales_report import report_for_chat
    sales_report, sales_facts = report_for_chat(session, chat, order, rid, article)
    from_sales = []
    for field in ("title", "vendor_code", "brand", "subject"):
        value = _real_title(sales_facts.get(field))
        if value and not card.get(field):
            card[field] = value
            from_sales.append(field)
    public_card = (seller_product or {}).get("public") or {}
    from_public = []
    for key, source_key in (("title","title"),("vendor_code","vendorCode"),("subject","subject"),
                            ("description","description"),("characteristics","characteristics")):
        value = public_card.get(source_key)
        if value and not card.get(key):
            card[key] = value
            from_public.append(key)
    title_from_chat = not catalog_title and bool(chat_title)
    price = _json(product.price_json, None) if product else None
    if not _product_matches(price, article) or not _has_product_price(price):
        price = None
    cache_info = review_raw(card.pop("_crm_cache", None))
    product_meta, price_meta = (review_raw(cache_info.get(key)) for key in ("product", "price"))
    cached_at = product.refreshed_at.isoformat() if product and product.refreshed_at else None
    product_at = product_meta.get("observed_at", cached_at) if product and not title_from_chat else None
    price_at = price_meta.get("observed_at", cached_at) if price else None
    order_context = {
        "review_order": review_order,
        "product_review_fields": from_review,
        "product_sales_fields": from_sales,
        "product_seller_fields": from_seller,
        "product_public_fields": from_public,
        **_purchase_fields(session, chat, good, order, rid),
        "nm_id": article,
        "product_title": card["title"],
        "rid": rid,
        "order_id": order.order_id if order else None,
        "need_refund": order.need_refund if order else _pick(good, "needRefund"),
        "status": order.status if order else None,
        "sale_model": order.sale_model if order else None,
        "warehouse": order.warehouse if order else None,
        "office": order.office if order else None,
    }
    _complete_order(session, chat, good, order, order_context, returns, sales_facts)
    warnings = _case_warnings(session, chat, rid, product)
    review_payload = _review_payload(session, chat, rid, review, detail, candidates)
    return {
        "source": "cache" if product or order else "chat",
        "card": card,
        "chat_context": order_context,
        "sales_report": sales_report,
        "product_feedback": product_feedback,
        "seller_product": seller_product,
        "price": price,
        "review": review_payload,
        "return": returns.summary,
        "order": {
            "sources": list(dict.fromkeys(["chat", order.source] if order else ["chat"])) + (["sales_report"] if sales_report else []),
            "field_freshness": {
                "chat": chat.updated_at.isoformat() if chat.updated_at else None,
                "sales_report": sales_report["observed_at"] if sales_report else None,
                "order": order.refreshed_at.isoformat() if order else None,
                "product": product_at,
                "price": price_at,
            },
            "blocks": {
                "chat_order": {
                    "source": order.source if order else "chat",
                    "observed_at": order.refreshed_at.isoformat() if order else (chat.updated_at.isoformat() if chat.updated_at else None),
                },
                "product": {
                    "source": product.source if not title_from_chat and product and product.card_json not in ("", "{}") else "chat",
                    "observed_at": product_at, "stale": bool(product_meta.get("stale")),
                },
                "price": {
                    "source": product.source if price else None,
                    "observed_at": price_at, "stale": bool(price_meta.get("stale")),
                },
            },
        },
        "case_context": {
            **returns.context,
            "review_status": review_payload["status_label"],
            "review_rating": detail.get("rating"),
            "original_review": review_payload["first_saved_version"],
            "current_review": review_payload["current_version"],
        },
        # SQLite drops the UTC offset. Browsers must not infer the workstation time zone.
        "freshness": {
            "product": _aware(product.refreshed_at).isoformat() if product else None,
            "order": _aware(order.refreshed_at).isoformat() if order else None,
            "review": _aware(review.updated_at).isoformat() if review else None,
            "return": returns.refreshed_at,
        },
        "warnings": warnings,
        "diagnostics": {"cached": True, "network_requests": 0},
    }
