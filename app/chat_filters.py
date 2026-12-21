"""Composable local chat-list predicates with account-scoped case links.

A shared article is not evidence that a review or return belongs to a chat.
Those filters require the confirmed order RID associated with that chat.
"""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import String, case, cast, exists, func, or_, select

from .models import (
    Chat, ChatNote, ManagerReport, OrderSnapshot, ProductSnapshot,
    ReturnHistorySnapshot, ReturnSnapshot, ReviewSnapshot,
)


def _json_text(column, path: str):
    """Avoid an invalid legacy JSON blob breaking the entire filtered list."""
    return case((func.json_valid(column) == 1, cast(func.json_extract(column, path), String)), else_=None)


def _linked_review(*, rating: int | None = None, status: str | None = None,
                   category: str | None = None):
    query = select(ReviewSnapshot.id).join(
        OrderSnapshot,
        (OrderSnapshot.account_id == ReviewSnapshot.account_id) &
        (OrderSnapshot.rid == ReviewSnapshot.rid),
    ).where(
        OrderSnapshot.chat_id == Chat.id,
        OrderSnapshot.account_id == Chat.account_id,
        ReviewSnapshot.account_id == Chat.account_id,
    ).correlate(Chat)
    if rating is not None:
        query = query.where(ReviewSnapshot.rating == rating)
    if status:
        query = query.where(ReviewSnapshot.status_code == status)
    if category:
        nested_category = case((
            _json_text(ReviewSnapshot.raw_json, "$._f12_observation.source") == "seller_internal_fetch",
            _json_text(ReviewSnapshot.raw_json, "$._f12_observation.productInfo.category"),
        ), else_=None)
        legacy_category = case((
            _json_text(ReviewSnapshot.raw_json, "$.productDetails").is_(None),
            _json_text(ReviewSnapshot.raw_json, "$.productInfo.category"),
        ), else_=None)
        query = query.where(func.coalesce(nested_category, legacy_category) == category)
    return exists(query)


def _linked_return(*, status: str | None = None):
    query = select(ReturnSnapshot.id).join(
        OrderSnapshot,
        (OrderSnapshot.account_id == ReturnSnapshot.account_id) &
        (OrderSnapshot.rid == ReturnSnapshot.rid),
    ).where(
        OrderSnapshot.chat_id == Chat.id,
        OrderSnapshot.account_id == Chat.account_id,
        ReturnSnapshot.account_id == Chat.account_id,
    ).correlate(Chat)
    if status:
        key, value = (status.split(":", 1) if ":" in status else ("status", status))
        if key not in {"status", "statusEx"} or not value.strip():
            raise HTTPException(422, "return_status должен быть кодом status или statusEx")
        path = "$.statusEx" if key == "statusEx" else "$.status"
        query = query.where(_json_text(ReturnSnapshot.raw_json, path) == value.strip())
    return exists(query)


def _linked_return_history():
    return exists(select(ReturnHistorySnapshot.id).join(
        OrderSnapshot,
        (OrderSnapshot.account_id == ReturnHistorySnapshot.account_id) &
        (OrderSnapshot.rid == ReturnHistorySnapshot.rid),
    ).where(
        OrderSnapshot.chat_id == Chat.id,
        OrderSnapshot.account_id == Chat.account_id,
        ReturnHistorySnapshot.account_id == Chat.account_id,
    ).correlate(Chat))


def build_chat_filter_conditions(*, activity=Chat.updated_at, report_filter: str = "all", note_filter: str = "all",
                                 article: str = "", category: str = "",
                                 date_from: date | None = None, date_to: date | None = None,
                                 review_filter: str = "all", review_rating: int | None = None,
                                 review_status: str = "", return_filter: str = "all",
                                 return_status: str = "") -> list:
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "date_from позже date_to")
    conditions = []
    moscow = ZoneInfo("Europe/Moscow")
    if report_filter != "all":
        reports = exists(select(ManagerReport.id).where(
            ManagerReport.chat_id == Chat.id,
            ManagerReport.account_id == Chat.account_id,
        ).correlate(Chat))
        if report_filter == "missing":
            conditions.append(~reports)
        else:
            conditions.append(exists(select(ManagerReport.id).where(
                ManagerReport.chat_id == Chat.id,
                ManagerReport.account_id == Chat.account_id,
                ManagerReport.status == report_filter,
            ).correlate(Chat)))
    if note_filter != "all":
        notes = exists(select(ChatNote.id).where(
            ChatNote.chat_id == Chat.id,
            ChatNote.account_id == Chat.account_id,
            func.length(func.trim(ChatNote.text)) > 0,
        ).correlate(Chat))
        conditions.append(notes if note_filter == "present" else ~notes)
    exact_article = article.strip()
    if exact_article:
        conditions.append(or_(Chat.article == exact_article, Chat.seller_article == exact_article))
    exact_category = category.strip()
    if exact_category:
        category_from_card = exists(select(ProductSnapshot.id).where(
            ProductSnapshot.account_id == Chat.account_id,
            ProductSnapshot.nm_id == Chat.article,
            _json_text(ProductSnapshot.card_json, "$.subject") == exact_category,
        ).correlate(Chat))
        conditions.append(or_(category_from_card, _linked_review(category=exact_category)))
    if date_to and not date_from:
        conditions.append(activity > datetime(1970, 1, 1))
    if date_from:
        conditions.append(activity >= datetime.combine(date_from, time.min, moscow).astimezone(timezone.utc))
    if date_to:
        conditions.append(activity <= datetime.combine(date_to, time.max, moscow).astimezone(timezone.utc))
    if review_filter == "absent":
        conditions.append(~_linked_review())
    elif review_filter == "present":
        conditions.append(_linked_review(rating=review_rating, status=review_status.strip()))
    if review_filter != "present" and (review_rating is not None or review_status.strip()):
        conditions.append(_linked_review(rating=review_rating, status=review_status.strip()))
    linked_claim = _linked_return()
    linked_history = _linked_return_history()
    if return_filter == "absent":
        conditions.extend((~linked_claim, ~linked_history))
    elif return_filter == "present":
        conditions.append(or_(_linked_return(status=return_status.strip()) if return_status.strip() else linked_claim,
                              linked_history if not return_status.strip() else False))
    if return_filter != "present" and return_status.strip():
        conditions.append(_linked_return(status=return_status.strip()))
    return conditions
