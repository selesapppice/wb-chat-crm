"""Keep the verified Seller Fetch projection separate from official WB review JSON.

Only the fields needed by the local CRM are retained. The timestamp describes
when they were observed, not when WB last changed the review.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from .review_answer_evidence import (
    EVIDENCE_KEY, LIST_FILTER_KEY, has_text, official_answer_observation, review_answer_state, seller_answer_observation,
)


F12_KEY = "_f12_observation"
OFFICIAL_KEY = "_official_source"
ANSWER_SOURCE_KEY = "_seller_answer_source"
LINK_KEYS = ("parentFeedbackId", "childFeedbackId")
# Only these explicitly labelled WB fields can establish original content.
ORIGINAL_FIELDS = {
    "text": ("originalReviewText", "initialReviewText", "originalFeedbackText"),
    "pros": ("originalPros", "initialPros"),
    "cons": ("originalCons", "initialCons"),
    "rating": ("originalProductValuation", "originalRating", "initialRating"),
}
OFFICIAL_HINTS = frozenset({
    "productDetails", "productValuation", "srid", "reviewStatus", "feedbackStatus",
    "state", "originalReviewText", "initialReviewText", "isDeleted", "deletedByUser",
    "complaintApproved", "isComplaintApproved", "isPublished", "visible",
})


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _observed_at(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None


def review_raw(value: str | dict[str, Any] | None) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if value is None or value == "":
        return {}
    try:
        return _object(json.loads(value or "{}"))
    except (TypeError, ValueError):
        return {}


def review_text(raw: dict[str, Any], *names: str) -> str | None:
    return next((raw[key] for key in names if isinstance(raw.get(key), str)), None)


def _looks_official(raw: dict[str, Any]) -> bool:
    return raw.get(OFFICIAL_KEY) == "wb_feedback_api" or any(key in raw for key in OFFICIAL_HINTS)


def valid_feedback_id(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 180 and value.strip() == value


def project_f12_review(item: dict[str, Any], observed_at: datetime | None) -> dict[str, Any] | None:
    """Return a small, source-labelled projection of a confirmed Seller Fetch item."""
    product = _object(item.get("productInfo"))
    info = _object(item.get("feedbackInfo"))
    complaint = _object(_object(item.get("supplierComplaints")).get("feedbackComplaint"))
    links = {key: item[key] for key in LINK_KEYS if valid_feedback_id(item.get(key))}
    if not product and not info and not complaint and not links:
        return None
    product_fields = {key: product[key] for key in ("nmId", "wbArticle", "name", "supplierArticle", "category")
                      if key in product and isinstance(product[key], (str, int, float))}
    info_fields = {key: info[key] for key in ("rid", "isHidden", "excludedFromRating", "excludeFromRating")
                   if key in info and isinstance(info[key], (str, int, float, bool, list, dict, type(None)))}
    complaint_fields = {"status": complaint["status"]} if isinstance(complaint.get("status"), str) else {}
    valuation = item.get("valuation")
    return {
        **links,
        "source": "seller_internal_fetch",
        "observed_at": _utc(observed_at).isoformat() if observed_at is not None else None,
        "rid": str(info["rid"]) if info.get("rid") not in (None, "") else None,
        "valuation": valuation if isinstance(valuation, int) and not isinstance(valuation, bool) else None,
        "productInfo": product_fields,
        "feedbackInfo": info_fields,
        "supplierComplaints": {"feedbackComplaint": complaint_fields} if complaint_fields else {},
    }


def f12_projection(raw: str | dict[str, Any] | None, *, legacy_observed_at: datetime | None = None) -> dict[str, Any] | None:
    """Read both the new projection and old internal-only snapshots."""
    value = review_raw(raw)
    saved = value.get(F12_KEY)
    if isinstance(saved, dict) and saved.get("source") == "seller_internal_fetch":
        return saved
    # The official feedback API uses productDetails. The Seller Fetch adapter
    # used to place productInfo/feedbackInfo directly at the top level.
    if not _looks_official(value) and (
        "productInfo" in value or "feedbackInfo" in value or "supplierComplaints" in value
    ):
        return project_f12_review(value, legacy_observed_at)
    return None


def _retain_rid(latest: dict[str, Any], earlier: dict[str, Any]) -> dict[str, Any]:
    """Keep the provenance of a missing Seller RID without re-dating it."""
    info = _object(latest.get("feedbackInfo"))
    if latest.get("rid") not in (None, "") or info.get("rid") not in (None, ""):
        return latest
    old_info = _object(earlier.get("feedbackInfo"))
    values = [v for v in (earlier.get("rid"), old_info.get("rid")) if v not in (None, "")]
    if not values or any(type(v) not in (int, str) or not valid_feedback_id(str(v)) for v in values):
        return latest
    articles = {str(value) for sample in (latest, earlier)
                for value in (_object(sample.get("productInfo")).get("nmId"),
                              _object(sample.get("productInfo")).get("wbArticle"), sample.get("rid_nm_id"))
                if value not in (None, "")}
    if len(articles) > 1 or len({str(v) for v in values}) != 1:
        return latest
    retained = {**latest, "rid": str(values[0]), "feedbackInfo": {**info, "rid": values[-1]},
                "rid_observed_at": earlier.get("rid_observed_at", earlier.get("observed_at"))}
    # A second sparse response must still be checked against the original article.
    if articles and not _object(latest.get("productInfo")).get("nmId"):
        retained["rid_nm_id"] = next(iter(articles))
    return retained


def _newer(existing: dict[str, Any] | None, incoming: dict[str, Any] | None) -> dict[str, Any] | None:
    if incoming is None:
        return existing
    if existing is None:
        return incoming
    old_at = _observed_at(existing.get("observed_at"))
    new_at = _observed_at(incoming.get("observed_at"))
    if old_at is not None and (new_at is None or old_at > new_at):
        latest, earlier = existing, incoming
    else:
        latest, earlier = incoming, existing
    if not any(valid_feedback_id(sample.get(key)) for sample in (existing, incoming) for key in LINK_KEYS):
        return _retain_rid(latest, earlier)
    # A link-only Fetch item contains no newer observation of the product or its status.
    has_details = any(latest.get(k) for k in ("productInfo", "feedbackInfo", "supplierComplaints", "valuation"))
    base = latest if has_details else earlier
    merged = dict(base)
    prior_product = _object(earlier.get("productInfo"))
    latest_product = _object(latest.get("productInfo"))
    articles = {str(product[key]) for product in (prior_product, latest_product)
                for key in ("nmId", "wbArticle") if product.get(key) not in (None, "")}
    if len(articles) <= 1:
        merged["productInfo"] = {**prior_product, **latest_product}
    dates = {}
    for key in LINK_KEYS:
        found = [sample for sample in (existing, incoming) if valid_feedback_id(sample.get(key))]
        if not found:
            continue
        observations = [(_object(sample.get("link_observed_at")).get(key, sample.get("observed_at")),
                         sample[key]) for sample in found]
        date, value = max(reversed(observations), key=lambda pair: _observed_at(pair[0]) or datetime.min.replace(tzinfo=timezone.utc))
        merged[key] = value
        if date != merged.get("observed_at"):
            dates[key] = date
    merged.pop("link_observed_at", None)
    if dates:
        merged["link_observed_at"] = dates
    return _retain_rid(merged, earlier)


def merge_official_review_raw(existing: str | dict[str, Any] | None, incoming: dict[str, Any],
                              *, legacy_observed_at: datetime | None = None, prior_answer_state: str | None = None) -> str:
    """Official JSON replaces only official JSON, preserving F12 provenance."""
    merged = {key: value for key, value in incoming.items()
              if key not in {F12_KEY, OFFICIAL_KEY, ANSWER_SOURCE_KEY, EVIDENCE_KEY, LIST_FILTER_KEY}}
    old = review_raw(existing)
    answer_state = official_answer_observation(incoming)
    if answer_state is not None:
        evidence = {"state": answer_state, "source": "official",
                    "text_confirmed": answer_state == "answered" and has_text(_object(incoming.get("answer")).get("text"))}
        if type(incoming.get(LIST_FILTER_KEY)) is bool:
            evidence["processed"] = incoming[LIST_FILTER_KEY]
        merged[EVIDENCE_KEY] = evidence
    elif isinstance(old.get(EVIDENCE_KEY), dict):
        merged[EVIDENCE_KEY] = old[EVIDENCE_KEY]
    elif old:
        retained = prior_answer_state or review_answer_state(None, old)
        merged[EVIDENCE_KEY] = {"state": retained, "source": "retained_snapshot"}
    saved = f12_projection(old, legacy_observed_at=legacy_observed_at)
    legacy_seller = saved is not None and F12_KEY not in old
    for key in LINK_KEYS:
        if not legacy_seller and key not in incoming and valid_feedback_id(old.get(key)):
            merged[key] = old[key]
    if has_text(_object(incoming.get("answer")).get("text")):
        merged[ANSWER_SOURCE_KEY] = "official"
    elif old.get(ANSWER_SOURCE_KEY) in ("internal", "official"):
        merged[ANSWER_SOURCE_KEY] = old[ANSWER_SOURCE_KEY]
    for field, names in ORIGINAL_FIELDS.items():
        old_value = _original_value(old, field)
        if _original_value(incoming, field) is None and old_value is not None:
            merged[names[0]] = old_value
    if not isinstance(incoming.get("wasViewed"), bool):
        merged.pop("wasViewed", None)
        if isinstance(old.get("wasViewed"), bool):
            merged["wasViewed"] = old["wasViewed"]
    merged[OFFICIAL_KEY] = "wb_feedback_api"
    if saved is not None:
        merged[F12_KEY] = saved
    return json.dumps(merged, ensure_ascii=False, default=str)


def _original_value(raw: dict[str, Any], field: str) -> str | int | None:
    for key in ORIGINAL_FIELDS[field]:
        value = raw.get(key)
        if field == "rating":
            if type(value) is int and 1 <= value <= 5:
                return value
        elif isinstance(value, str):
            return value
    return None


def original_content(raw: dict[str, Any]) -> dict[str, Any]:
    return {field: _original_value(raw, field) for field in ORIGINAL_FIELDS}


def _with_projection(original, previous, selected):
    if _looks_official(original) or previous is None:
        merged = {key: value for key, value in original.items() if key != F12_KEY}
    else:
        # A legacy Fetch copy must not be relabelled as official data.
        merged = {}
    if selected is not None:
        merged[F12_KEY] = selected
    if isinstance(original.get("wasViewed"), bool):
        merged["wasViewed"] = original["wasViewed"]
    if original.get(ANSWER_SOURCE_KEY) in ("internal", "official"):
        merged[ANSWER_SOURCE_KEY] = original[ANSWER_SOURCE_KEY]
    if isinstance(original.get(EVIDENCE_KEY), dict):
        merged[EVIDENCE_KEY] = original[EVIDENCE_KEY]
    return merged


def merge_internal_review_raw(existing: str | dict[str, Any] | None, incoming: dict[str, Any],
                              observed_at: datetime, *, legacy_observed_at: datetime | None = None) -> str:
    """Keep a fresh F12 projection while retaining any official top-level JSON."""
    original = review_raw(existing)
    previous_projection = f12_projection(original, legacy_observed_at=legacy_observed_at)
    selected = _newer(previous_projection, project_f12_review(incoming, observed_at))
    merged = _with_projection(original, previous_projection, selected)
    previous_dates = [date for date in (
        _utc(legacy_observed_at), _observed_at((previous_projection or {}).get("observed_at")),
    ) if date is not None]
    if not previous_dates or _utc(observed_at) >= max(previous_dates):
        if isinstance(incoming.get("wasViewed"), bool):
            merged["wasViewed"] = incoming["wasViewed"]
        if has_text(_object(incoming.get("answer")).get("answerText")):
            merged[ANSWER_SOURCE_KEY] = "internal"
        observed = seller_answer_observation(incoming)
        if observed is not None:
            merged[EVIDENCE_KEY] = {"state": observed, "source": "seller_internal_fetch",
                                    "text_confirmed": observed == "answered" and has_text(_object(incoming.get("answer")).get("answerText"))}
    return json.dumps(merged, ensure_ascii=False, default=str)


def backfill_review_f12_from_observations(session: Any, *, account_id: str,
                                          dry_run: bool = True) -> dict[str, int]:
    """Restore retained Seller Fetch projections for one exact cabinet.

    The caller owns the transaction. This function never changes review status,
    rating, media, or the official data; a dry run is the default.
    """
    from sqlalchemy import select

    from .internal_adapters import REVIEWS_PATH
    from .models import InternalWbObservation, ReviewSnapshot

    observations = session.scalars(select(InternalWbObservation).where(
        InternalWbObservation.account_id == account_id,
        InternalWbObservation.source_key == "feedback_internal",
        InternalWbObservation.host == "seller-reviews.wildberries.ru",
        InternalWbObservation.path == REVIEWS_PATH,
        InternalWbObservation.method == "GET",
    ).order_by(InternalWbObservation.observed_at, InternalWbObservation.id)).all()
    latest: dict[str, dict[str, Any]] = {}
    for observation in observations:
        items = _object(review_raw(observation.response_json).get("data")).get("feedbacks")
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or item.get("id") in (None, ""):
                continue
            feedback_id = str(item["id"])
            candidate = project_f12_review(item, observation.observed_at)
            if candidate is None:
                continue
            latest[feedback_id] = _newer(latest.get(feedback_id), candidate)
    reviews = {row.feedback_id: row for row in session.scalars(select(ReviewSnapshot).where(
        ReviewSnapshot.account_id == account_id,
        ReviewSnapshot.feedback_id.in_(list(latest)),
    ))} if latest else {}
    changed = 0
    for feedback_id, incoming in latest.items():
        review = reviews.get(feedback_id)
        if review is None:
            continue
        original = review_raw(review.raw_json)
        existing = f12_projection(original, legacy_observed_at=review.last_seen_at)
        selected = _newer(existing, incoming)
        if selected == existing:
            continue
        changed += 1
        if not dry_run:
            review.raw_json = json.dumps(_with_projection(original, existing, selected), ensure_ascii=False, default=str)
    return {
        "observations_scanned": len(observations),
        "feedback_ids_observed": len(latest),
        "reviews_matched": len(reviews),
        "reviews_restorable": changed,
    }
