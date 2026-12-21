"""Select account-scoped WB article IDs already identified by local CRM records.

Rating 2.0 starts from the external ``Номенклатура`` sheet. CRM has not yet
imported that sheet, so this union is explicitly a known-product scope, not a
complete cabinet catalogue. Opaque order-feed product IDs are excluded until
their equivalence to WB nmId is confirmed.
"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    Account, Chat, ItemRatingSnapshot, ManagerReport, OfficialOrderFeedSnapshot,
    OrderSnapshot, ProductSnapshot, ReturnHistorySnapshot,
    ReviewSnapshot, SellerFeedbackSnapshot,
)
from .question_repository import QuestionSnapshot


def _nm_id(value: object) -> str | None:
    normalized = re.sub(r"\s+", "", str(value or "").replace("\u00a0", ""))
    return normalized if re.fullmatch(r"[0-9]+", normalized) else None


def eligible_fg_articles(db: Session, account_id: str) -> list[str]:
    """Return sorted, unique nmIds from explicit product fields in this account.

    No remote calls are made. Disabled or unknown accounts return no articles.
    Demo chats are excluded. F/G's own prior snapshots stay in scope for
    refresh even when the originating review is no longer in the local cache.
    """
    enabled = db.scalar(select(Account.enabled).where(Account.id == account_id))
    if enabled is not True:
        return []

    sources = (
        (ProductSnapshot, ProductSnapshot.nm_id),
        (ReviewSnapshot, ReviewSnapshot.nm_id),
        (QuestionSnapshot, QuestionSnapshot.nm_id),
        (OrderSnapshot, OrderSnapshot.nm_id),
        (OfficialOrderFeedSnapshot, OfficialOrderFeedSnapshot.nm_id),
        (ReturnHistorySnapshot, ReturnHistorySnapshot.nm_id),
        (ItemRatingSnapshot, ItemRatingSnapshot.nm_id),
        (ManagerReport, ManagerReport.nm_id),
        (SellerFeedbackSnapshot, SellerFeedbackSnapshot.nm_id),
    )
    ids: set[str] = set()
    for model, column in sources:
        for value in db.scalars(select(column).where(model.account_id == account_id).distinct()):
            normalized = _nm_id(value)
            if normalized:
                ids.add(normalized)
    for value in db.scalars(select(Chat.article).where(
        Chat.account_id == account_id, Chat.is_demo.is_(False),
    ).distinct()):
        normalized = _nm_id(value)
        if normalized:
            ids.add(normalized)
    return sorted(ids, key=lambda value: (len(value), value))
