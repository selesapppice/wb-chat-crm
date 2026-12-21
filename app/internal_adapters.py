from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import OrderFeedSnapshot, ReturnSnapshot, ReviewSnapshot, ReviewVersion
from .question_repository import QuestionSnapshot, merge_question_fields
from .review_f12 import _utc, merge_internal_review_raw, review_text
from .review_answer_evidence import answer_signature, has_text
from .return_f12 import save_seller_return
from .negative_events import observe_rating, reconcile_earlier_rating


REVIEWS_PATH = "/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/feedbacks"
REVIEWS_COMPLAINTS_PATH = REVIEWS_PATH + "/complaints"
QUESTIONS_PATH = "/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/questions"
SELLER_REVIEWS_HOST = "seller-reviews.wildberries.ru"
CATALOG_CAPTURES = (("feedback_internal", REVIEWS_PATH), ("feedback_internal", REVIEWS_COMPLAINTS_PATH),
                    ("questions_internal", QUESTIONS_PATH))
CLAIMS_PATH = "/ns/api/suppliers-product-checking/api/v2/claims/getClaimsObjects"
FBS_ORDERS_PATH = "/ns/marketplace-app/marketplace-remote-wh/api/v3/portal/orders/new"
DBS_ORDERS_PATH = "/ns/dbs-portal/marketplace-dbs/api/v3/portal/dbs/orders/new"
ORDER_FEED_PATH = "/ns/orders-api/content-analytics/api/v1/order-feed/orders"


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _items(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _text(value: Any) -> str | None:
    return str(value) if value not in (None, "") else None


def _when(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value) / 1000 if abs(float(value)) > 10_000_000_000 else float(value)
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            return None
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            return None
    return None


def _review_status(item: dict[str, Any]) -> dict[str, Any]:
    info = _dict(item.get("feedbackInfo"))
    complaints = _dict(_dict(item.get("supplierComplaints")).get("feedbackComplaint"))
    complaint = _text(complaints.get("status"))
    complaint_lower = (complaint or "").casefold()
    if complaint and complaint_lower not in {"unknown", "none", "null"} and any(
        word in complaint_lower for word in ("approved", "accepted", "одобр")
    ):
        return {"code": "complaint_approved", "label": "Жалоба одобрена", "raw": f"feedbackComplaint.status={complaint}"}
    if info.get("excludedFromRating") is True:
        return {"code": "excluded", "label": "Исключён", "raw": "excludedFromRating=true"}
    if info.get("isHidden") is True:
        return {"code": "temporarily_hidden", "label": "Временно скрыт", "raw": "isHidden=true"}
    if info.get("isHidden") is False:
        return {"code": "visible", "label": "Виден", "raw": "isHidden=false"}
    return {"code": "unknown", "label": "Статус не определён", "raw": None}


def _apply_reviews(session: Session, account_id: str, response: dict[str, Any], observed_at: datetime) -> int:
    feedbacks = _items(_dict(response.get("data")).get("feedbacks"))
    changed = 0
    for item in feedbacks:
        feedback_id = _text(item.get("id"))
        if not feedback_id:
            continue
        info = _dict(item.get("feedbackInfo"))
        product = _dict(item.get("productInfo"))
        status = _review_status(item)
        review = session.scalar(select(ReviewSnapshot).where(
            ReviewSnapshot.account_id == account_id,
            ReviewSnapshot.feedback_id == feedback_id,
        ))
        is_new = review is None
        if is_new:
            review = ReviewSnapshot(account_id=account_id, feedback_id=feedback_id)
            session.add(review)
            session.flush()
        prior_seen_at = review.last_seen_at
        previous_answer = answer_signature(review)
        incoming_fresh = is_new or prior_seen_at is None or _utc(observed_at) >= _utc(prior_seen_at)
        rid = _text(info.get("rid"))
        nm_id = _text(product.get("nmId"))
        rating = item.get("valuation") if type(item.get("valuation")) is int and 1 <= item["valuation"] <= 5 else None
        text = review_text(info, "feedbackText")
        pros = review_text(info, "feedbackTextPros")
        cons = review_text(info, "feedbackTextCons")
        content_hash = hashlib.sha256(json.dumps(
            [status["code"], status["raw"], rating, text, pros, cons], ensure_ascii=False,
        ).encode("utf-8")).hexdigest()
        exists = session.scalar(select(ReviewVersion.id).where(
            ReviewVersion.review_id == review.id,
            ReviewVersion.content_hash == content_hash,
        ))
        if exists is None:
            session.add(ReviewVersion(
                review_id=review.id, content_hash=content_hash, status=status["label"],
                status_raw=status["raw"], source="internal", rating=rating,
                text=text, pros=pros, cons=cons, captured_at=observed_at,
            ))
            changed += 1
        if incoming_fresh or not review.rid:
            review.rid = rid or review.rid
        if incoming_fresh or not review.nm_id:
            review.nm_id = nm_id or review.nm_id
        explicit = status["code"] != "unknown"
        if explicit and (review.status_observed_at is None or _utc(observed_at) >= _utc(review.status_observed_at)):
            review.status = status["label"]
            review.status_code = status["code"]
            review.status_raw = status["raw"]
            review.status_source = "internal"
            review.status_explicit = True
            review.status_observed_at = observed_at
        if incoming_fresh and rating is not None:
            review.rating = rating
        review.original_text = review.original_text if review.original_text is not None else text
        review.original_pros = review.original_pros if review.original_pros is not None else pros
        review.original_cons = review.original_cons if review.original_cons is not None else cons
        if incoming_fresh and text is not None:
            review.current_text = text
        if incoming_fresh and pros is not None:
            review.current_pros = pros
        if incoming_fresh and cons is not None:
            review.current_cons = cons
        if incoming_fresh:
            media = _dict(json.loads(review.media_json or "{}"))
            if isinstance(info.get("photos"), list):
                media["photos"] = info["photos"]
            if isinstance(info.get("video"), (str, list, dict)):
                media["video"] = info["video"]
            review.media_json = json.dumps(media, ensure_ascii=False, default=str)
        answer = _dict(item.get("answer"))
        if incoming_fresh and has_text(answer.get("answerText")):
            review.seller_answer_text = answer["answerText"]
        if incoming_fresh and "status" in answer:
            review.seller_answer_status = _text(answer.get("status"))
        if incoming_fresh and ("updatedDate" in answer or "createdDate" in answer):
            review.seller_answer_updated_at = _when(answer.get("updatedDate")) or _when(answer.get("createdDate"))
        if incoming_fresh:
            review.review_created_at = _when(item.get("createdDate")) or review.review_created_at
            observe_rating(session, review, rating, observed_at)
        elif rating is not None:
            reconcile_earlier_rating(session, review, rating, observed_at)
        review.raw_json = merge_internal_review_raw(
            review.raw_json, item, observed_at, legacy_observed_at=None if is_new else prior_seen_at,
        )
        if incoming_fresh:
            review.last_seen_at = observed_at
            review.updated_at = observed_at
            if exists is not None and answer_signature(review) != previous_answer:
                changed += 1
        if review.rid:
            from .case_services import _update_linked_chat_status
            _update_linked_chat_status(session, review)
    return changed


def _apply_questions(session: Session, account_id: str, response: dict[str, Any], observed_at: datetime) -> int:
    questions = _items(_dict(response.get("data")).get("questions"))
    indicators = _dict(response.get("_crm_question_rows"))
    changed = 0
    seen = {}
    for item in questions:
        question_id = _text(item.get("id"))
        if not question_id:
            continue
        info = _dict(item.get("questionInfo"))
        product = _dict(item.get("productInfo"))
        answer = _dict(item.get("answer"))
        row = seen.get(question_id)
        if row is None:
            row = session.scalar(select(QuestionSnapshot).where(
                QuestionSnapshot.account_id == account_id,
                QuestionSnapshot.question_id == question_id,
            ))
        if row is None:
            row = QuestionSnapshot(account_id=account_id, question_id=question_id)
            session.add(row)
            changed += 1
        seen[question_id] = row
        fields = {
            "nm_id": _text(product.get("nmId")),
            "supplier_article": _text(product.get("supplierArticle")),
            "product_name": _text(product.get("name")),
            "text": _text(info.get("text")),
            "answer_text": _text(answer.get("answerText")),
            "answer_created_at": _when(answer.get("createdDate")),
            "state": _text(info.get("status")),
            "question_created_at": _when(item.get("createdDate")),
            "was_viewed": item.get("wasViewed") if isinstance(item.get("wasViewed"), bool) else None,
            "is_answered": True if _text(answer.get("answerText")) else None,
        }
        if merge_question_fields(row, fields, observed_at, official=False):
            changed += 1
        codes = indicators.get(question_id)
        if (codes in ([], ["sales_impact"], ["product_specs"], ["sales_impact", "product_specs"])
                and not row.is_answered and not row.answer_text and fields["text"] and fields["nm_id"]
                and row.text == fields["text"] and row.nm_id == fields["nm_id"]
                and _utc(row.last_seen_at) == _utc(observed_at)
                and (not row.wb_indicators_at or _utc(row.wb_indicators_at) < _utc(observed_at))):
            value = ",".join(codes)
            changed += int(value != row.wb_indicators)
            row.wb_indicators = value
            row.wb_indicators_at = observed_at
    return changed


def _apply_returns(
    session: Session, account_id: str, response: dict[str, Any], observed_at: datetime, *, archive: bool,
) -> int:
    claims = _items(_dict(response.get("result")).get("claims"))
    claims = [(str(c["ID"]).strip(), c) for c in claims if type(c.get("ID")) in (str, int)
              and 0 < len(str(c["ID"]).strip()) <= 180]
    numbers = {number for number, _ in claims}
    existing = {row.request_number: row for row in session.scalars(select(ReturnSnapshot).where(
        ReturnSnapshot.account_id == account_id, ReturnSnapshot.request_number.in_(numbers),
    ))} if numbers else {}
    existing.update({row.request_number: row for row in session.new if isinstance(row, ReturnSnapshot)
                     and row.account_id == account_id and row.request_number in numbers})
    changed = set()
    for request_number, claim in claims:
        snapshot = existing.get(request_number)
        if snapshot is None:
            snapshot = ReturnSnapshot(account_id=account_id, request_number=request_number, source="internal")
            session.add(snapshot)
            existing[request_number] = snapshot
        if save_seller_return(snapshot, claim, observed_at, archive=archive):
            changed.add(request_number)
    return len(changed)


def _apply_order_feed(session: Session, account_id: str, response: dict[str, Any], observed_at: datetime) -> int:
    projection = _dict(response.get("order_feed_projection"))
    changed = 0
    fields = (
        "status_raw", "cancel_type_raw", "created_raw", "updated_raw", "is_mp", "is_b2b",
        "seller_price_raw", "warehouse_title", "delivery_days", "delivery_hours",
        "product_id_raw", "product_name", "vendor_code", "brand_name", "subject_name",
        "product_photo_url", "feedback_rating_raw", "product_rating_raw",
    )
    for row in _items(projection.get("orders")):
        feed_order_id = row.get("feed_order_id")
        if not isinstance(feed_order_id, str) or not feed_order_id or len(feed_order_id) > 180:
            continue
        snapshot = session.scalar(select(OrderFeedSnapshot).where(
            OrderFeedSnapshot.account_id == account_id,
            OrderFeedSnapshot.feed_order_id == feed_order_id,
        ))
        if snapshot is None:
            snapshot = OrderFeedSnapshot(account_id=account_id, feed_order_id=feed_order_id)
            session.add(snapshot)
            changed += 1
        elif snapshot.observed_at is not None:
            previous = snapshot.observed_at
            if previous.tzinfo is None:
                previous = previous.replace(tzinfo=timezone.utc)
            if observed_at < previous:
                continue
            changed += 1
        else:
            changed += 1
        for field in fields:
            value = row.get(field)
            if value is not None:
                setattr(snapshot, field, value)
        snapshot.observed_at = observed_at
    return changed


def apply_internal_observation(
    session: Session, *, account_id: str, source_key: str, host: str, path: str,
    response: Any, observed_at: datetime, method: str = "GET",
) -> dict[str, Any]:
    if not isinstance(response, dict):
        return {"adapter": None, "changed": 0}
    if host == "seller-reviews.wildberries.ru" and path in {REVIEWS_PATH, REVIEWS_COMPLAINTS_PATH} and source_key == "feedback_internal":
        return {"adapter": "feedback_internal_v1", "changed": _apply_reviews(session, account_id, response, observed_at)}
    if host == "seller-reviews.wildberries.ru" and path == QUESTIONS_PATH and source_key == "questions_internal":
        return {"adapter": "questions_internal_v1", "changed": _apply_questions(session, account_id, response, observed_at)}
    if host == "seller.wildberries.ru" and path == CLAIMS_PATH and source_key in {"return_internal", "return_archive_internal"}:
        return {
            "adapter": "return_internal_v1",
            "changed": _apply_returns(session, account_id, response, observed_at, archive=source_key == "return_archive_internal"),
        }
    if (host == "seller-content.wildberries.ru" and path == ORDER_FEED_PATH
            and method == "POST" and source_key == "order_feed_internal"):
        return {"adapter": "order_feed_internal_v1", "changed": _apply_order_feed(session, account_id, response, observed_at)}
    if host == "marketplace.wildberries.ru" and path in {FBS_ORDERS_PATH, DBS_ORDERS_PATH}:
        # Endpoint подтверждён, но Железогло вернул orders=[]: поля непустого заказа пока не доказаны.
        return {"adapter": "orders_schema_pending_nonempty_sample", "changed": 0}
    return {"adapter": None, "changed": 0}
