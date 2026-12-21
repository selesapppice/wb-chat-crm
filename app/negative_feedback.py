"""Local AN-05 controls: cabinet thresholds and manual review reasons.

No route in this module contacts Wildberries or changes a WB review.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .account_registry import LEGACY_ACCOUNT_IDS, is_enabled_account, viewer_accounts
from .database import SessionLocal
from .models import (
    NegativeReason, NegativeReviewClassification,
    NegativeReviewClassificationRevision, NegativeThresholdChange, ReviewSnapshot, utcnow,
)
from .review_f12 import f12_projection
from .request_guard import require_own_page
from .user_auth import Principal, owner_admin


router = APIRouter()
DEFAULT_NEGATIVE_THRESHOLD = 3
COMMON_REASONS = (
    ("defect", "Брак"),
    ("missing_parts", "Некомплект"),
    ("packaging", "Упаковка"),
    ("description_mismatch", "Не соответствует описанию"),
    ("other", "Другая причина"),
)
COMMON_CODES = {code for code, _ in COMMON_REASONS}


def get_negative_db():
    with SessionLocal() as db:
        yield db


DbSession = Annotated[Session, Depends(get_negative_db)]


class ThresholdUpdate(BaseModel):
    threshold: int = Field(ge=1, le=5)


class ReasonCreate(BaseModel):
    account_id: str
    code: str = Field(min_length=3, max_length=40)
    label: str = Field(min_length=2, max_length=120)
    scope: Literal["common", "category"]
    category_key: str | None = Field(default=None, max_length=120)


class ClassificationUpdate(BaseModel):
    reason_codes: list[str] = Field(default_factory=list, max_length=8)
    primary_reason_code: str | None = None


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _category(value: str | None) -> str | None:
    if not value:
        return None
    result = " ".join(value.strip().casefold().split())
    return result[:120] or None


def _local_write(request: Request) -> None:
    require_own_page(request)


def _principal(request: Request, *, manager: bool = False) -> Principal:
    principal: Principal | None = getattr(request.state, "auth_user", None)
    if principal is None:
        raise HTTPException(403, "setup_required")
    if manager and not owner_admin(principal):
        raise HTTPException(403, "Это действие доступно только владельцу CRM")
    return principal


def _account(db: Session, account_id: str) -> None:
    chosen = viewer_accounts.get()
    if (chosen and chosen.read_only and account_id not in chosen.ids) or not is_enabled_account(db, account_id, LEGACY_ACCOUNT_IDS):
        raise HTTPException(404, "account_not_found")


def _review(db: Session, account_id: str, feedback_id: str) -> ReviewSnapshot:
    _account(db, account_id)
    review = db.scalar(select(ReviewSnapshot).where(
        ReviewSnapshot.account_id == account_id, ReviewSnapshot.feedback_id == feedback_id,
    ))
    if review is None:
        raise HTTPException(404, "review_not_found")
    return review


def threshold_at(db: Session, account_id: str, event_at: datetime) -> int:
    """Return the threshold effective at a UTC event time; default was always 3."""
    event_time = _utc(event_at)
    threshold = db.scalar(select(NegativeThresholdChange.threshold).where(
        NegativeThresholdChange.account_id == account_id,
        NegativeThresholdChange.effective_at <= event_time,
    ).order_by(NegativeThresholdChange.effective_at.desc(), NegativeThresholdChange.id.desc()).limit(1))
    return DEFAULT_NEGATIVE_THRESHOLD if threshold is None else threshold


def current_threshold(db: Session, account_id: str) -> int:
    return threshold_at(db, account_id, utcnow())


def _threshold_view(db: Session, account_id: str, principal: Principal | None) -> dict:
    _account(db, account_id)
    changes = db.scalars(select(NegativeThresholdChange).where(
        NegativeThresholdChange.account_id == account_id,
    ).order_by(NegativeThresholdChange.effective_at.desc(), NegativeThresholdChange.id.desc())).all()
    return {
        "account_id": account_id,
        "threshold": changes[0].threshold if changes else DEFAULT_NEGATIVE_THRESHOLD,
        "effective_at": _iso(changes[0].effective_at) if changes else None,
        "editable": owner_admin(principal),
        "history": [{"id": row.id, "previous_threshold": row.previous_threshold,
                     "threshold": row.threshold, "effective_at": _iso(row.effective_at),
                     "actor_user_id": row.actor_user_id, "actor_name": row.actor_name}
                    for row in changes[:100]],
    }


@router.get("/api/negative-feedback/threshold")
def get_threshold(request: Request, db: DbSession, account_id: str):
    return _threshold_view(db, account_id, getattr(request.state, "auth_user", None))


@router.patch("/api/negative-feedback/threshold")
def update_threshold(body: ThresholdUpdate, request: Request, db: DbSession, account_id: str):
    _local_write(request)
    principal = _principal(request, manager=True)
    _account(db, account_id)
    before = current_threshold(db, account_id)
    if before != body.threshold:
        db.add(NegativeThresholdChange(
            account_id=account_id, previous_threshold=before, threshold=body.threshold,
            effective_at=utcnow(), actor_user_id=principal.id, actor_name=principal.display_name,
        ))
        db.commit()
    return _threshold_view(db, account_id, principal)


def _catalog(db: Session) -> list[dict]:
    reasons = [{"code": code, "label": label, "scope": "common", "category_key": None,
                "source": "built_in"} for code, label in COMMON_REASONS]
    reasons.extend({"code": row.code, "label": row.label, "scope": row.scope,
                    "category_key": row.category_key, "source": "manager"}
                   for row in db.scalars(select(NegativeReason).where(NegativeReason.active.is_(True)).order_by(
                       NegativeReason.scope, NegativeReason.category_key, NegativeReason.label,
                   )))
    return reasons


@router.get("/api/negative-feedback/reasons")
def get_reasons(request: Request, db: DbSession, account_id: str):
    _account(db, account_id)
    reasons = _catalog(db)
    principal: Principal | None = getattr(request.state, "auth_user", None)
    return {"account_id": account_id, "editable": owner_admin(principal),
            "reasons": reasons,
            "categories": sorted({row["category_key"] for row in reasons if row["category_key"]})}


@router.post("/api/negative-feedback/reasons", status_code=201)
def create_reason(body: ReasonCreate, request: Request, db: DbSession):
    _local_write(request)
    principal = _principal(request, manager=True)
    _account(db, body.account_id)
    code = body.code.strip().casefold()
    label = " ".join(body.label.strip().split())
    category_key = _category(body.category_key)
    if not re.fullmatch(r"[a-z][a-z0-9_]{2,39}", code) or not 2 <= len(label) <= 120:
        raise HTTPException(422, "invalid_reason")
    if body.scope == "category" and not category_key:
        raise HTTPException(422, "category_required")
    if body.scope == "common" and category_key:
        raise HTTPException(422, "category_not_allowed")
    if code in COMMON_CODES or db.get(NegativeReason, code):
        raise HTTPException(409, "reason_code_exists")
    db.add(NegativeReason(code=code, label=label, scope=body.scope, category_key=category_key,
                          created_by_user_id=principal.id, created_by_name=principal.display_name,
                          created_at=utcnow()))
    db.commit()
    return get_reasons(request, db, body.account_id)


def _codes(row: NegativeReviewClassification | None) -> list[str]:
    if row is None:
        return []
    try:
        values = json.loads(row.reason_codes_json or "[]")
        return values if isinstance(values, list) else []
    except (TypeError, ValueError):
        return []


def reason_breakdown(db: Session, review_keys: set[tuple[str, str]]) -> dict:
    """Count manually classified unique reviews in one selected exact-ID cohort."""
    if not review_keys:
        return {"classified_reviews": 0, "primary": [], "additional": []}
    accounts = {account_id for account_id, _ in review_keys}
    rows = db.scalars(select(NegativeReviewClassification).where(
        NegativeReviewClassification.account_id.in_(accounts),
    )).all()
    labels = {item["code"]: item["label"] for item in _catalog(db)}
    primary_counts: dict[str, int] = {}
    additional_counts: dict[str, int] = {}
    classified = 0
    for row in rows:
        if (row.account_id, row.feedback_id) not in review_keys:
            continue
        codes = set(_codes(row))
        if not codes:
            continue
        classified += 1
        if row.primary_reason_code in codes:
            code = row.primary_reason_code
            primary_counts[code] = primary_counts.get(code, 0) + 1
            codes.remove(code)
        for code in codes:
            additional_counts[code] = additional_counts.get(code, 0) + 1

    def display(counts: dict[str, int]) -> list[dict]:
        return sorted(({"code": code, "label": labels.get(code, code), "count": count}
                       for code, count in counts.items()), key=lambda item: (-item["count"], item["label"]))

    return {"classified_reviews": classified, "primary": display(primary_counts),
            "additional": display(additional_counts)}


def _classification_view(db: Session, review: ReviewSnapshot, *, history: bool) -> dict:
    row = db.get(NegativeReviewClassification, (review.account_id, review.feedback_id))
    f12 = f12_projection(review.raw_json, legacy_observed_at=review.last_seen_at)
    source_category = _category((f12 or {}).get("productInfo", {}).get("category"))
    result = {
        "account_id": review.account_id, "feedback_id": review.feedback_id,
        "reason_codes": _codes(row), "primary_reason_code": row.primary_reason_code if row else None,
        "category_key": row.category_key if row and row.category_key else source_category,
        "category_source": "manual_reason" if row and row.category_key and row.category_key != source_category
                           else "seller_internal_fetch" if source_category else None,
        "updated_at": _iso(row.updated_at) if row else None,
        "actor_user_id": row.updated_by_user_id if row else None,
        "actor_name": row.updated_by_name if row else None,
    }
    if history:
        revisions = db.scalars(select(NegativeReviewClassificationRevision).where(
            NegativeReviewClassificationRevision.account_id == review.account_id,
            NegativeReviewClassificationRevision.feedback_id == review.feedback_id,
        ).order_by(NegativeReviewClassificationRevision.id.desc()).limit(100)).all()
        result["history"] = [{"id": item.id, "before": json.loads(item.before_json),
                              "after": json.loads(item.after_json), "actor_user_id": item.actor_user_id,
                              "actor_name": item.actor_name, "changed_at": _iso(item.changed_at)}
                             for item in revisions]
    return result


@router.get("/api/negative-feedback/reviews/{account_id}/{feedback_id}")
def get_classification(db: DbSession, account_id: str, feedback_id: str):
    return _classification_view(db, _review(db, account_id, feedback_id), history=True)


@router.put("/api/negative-feedback/reviews/{account_id}/{feedback_id}")
def update_classification(body: ClassificationUpdate, request: Request, db: DbSession,
                          account_id: str, feedback_id: str):
    _local_write(request)
    principal = _principal(request)
    review = _review(db, account_id, feedback_id)
    codes = sorted(set(body.reason_codes))
    primary = body.primary_reason_code
    if len(codes) != len(body.reason_codes) or any(not isinstance(code, str) or not code for code in codes):
        raise HTTPException(422, "duplicate_or_invalid_reason")
    if (codes and primary not in codes) or (not codes and primary is not None):
        raise HTTPException(422, "primary_reason_required")
    catalog = {item["code"]: item for item in _catalog(db)}
    if any(code not in catalog for code in codes):
        raise HTTPException(422, "unknown_reason")
    categories = {catalog[code]["category_key"] for code in codes if catalog[code]["scope"] == "category"}
    if len(categories) > 1:
        raise HTTPException(422, "mixed_product_categories")
    f12 = f12_projection(review.raw_json, legacy_observed_at=review.last_seen_at)
    source_category = _category((f12 or {}).get("productInfo", {}).get("category"))
    selected_category = next(iter(categories), None)
    if source_category and selected_category and source_category != selected_category:
        raise HTTPException(422, "reason_category_mismatch")
    # A common-only or cleared classification inherits the source category at
    # read time; it must not freeze a possibly stale product category.
    category_key = selected_category
    row = db.get(NegativeReviewClassification, (account_id, feedback_id))
    before = {"reason_codes": _codes(row), "primary_reason_code": row.primary_reason_code if row else None,
              "category_key": row.category_key if row else None}
    after = {"reason_codes": codes, "primary_reason_code": primary, "category_key": category_key}
    if before != after:
        now = utcnow()
        if row is None:
            row = NegativeReviewClassification(account_id=account_id, feedback_id=feedback_id)
            db.add(row)
        row.reason_codes_json = json.dumps(codes, ensure_ascii=False)
        row.primary_reason_code = primary
        row.category_key = category_key
        row.version = (row.version or 0) + 1
        row.updated_by_user_id = principal.id
        row.updated_by_name = principal.display_name
        row.updated_at = now
        db.add(NegativeReviewClassificationRevision(
            account_id=account_id, feedback_id=feedback_id,
            before_json=json.dumps(before, ensure_ascii=False), after_json=json.dumps(after, ensure_ascii=False),
            actor_user_id=principal.id, actor_name=principal.display_name, changed_at=now,
        ))
        db.commit()
    return _classification_view(db, review, history=True)
