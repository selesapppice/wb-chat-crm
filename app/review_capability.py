"""Read observed eligibility only; this never authorizes or sends a WB action."""
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from sqlalchemy import select, func
from .models import InternalWbObservation

PATH = "/ns/fa-seller-api/reviews-ext-seller-portal/api/v1/feedbacks/chats/"
HOST = "seller-reviews.wildberries.ru"
SOURCE = "feedback_capability"


def _latest(db, account_id, rid):
    return db.scalar(select(InternalWbObservation).where(
        InternalWbObservation.account_id == account_id,
        InternalWbObservation.source_key == SOURCE,
        InternalWbObservation.host == HOST,
        InternalWbObservation.path == PATH + quote(rid, safe=""),
        InternalWbObservation.method == "GET",
    ).order_by(func.coalesce(InternalWbObservation.last_observed_at, InternalWbObservation.observed_at).desc(),
               InternalWbObservation.id.desc()).limit(1))


def saved_purchase_date(db, account_id, rid):
    """Purchase date from the Seller review response for this exact RID, or None."""
    if not rid:
        return None
    row = _latest(db, account_id, rid)
    if not row:
        return None
    try:
        body = json.loads(row.response_json)
        data = body.get("data") if isinstance(body, dict) and body.get("error") is False else None
        review = data.get("feedback") if isinstance(data, dict) else None
        info = review.get("feedbackInfo") if isinstance(review, dict) else None
        value = info.get("purchaseDate") if isinstance(info, dict) and info.get("rid") == rid else None
        if type(value) is int:
            moment = datetime.fromtimestamp(value / 1000 if value > 10**11 else value, timezone.utc)
        elif isinstance(value, str) and not value.startswith("0001-"):
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
            moment = moment.astimezone(timezone.utc) if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
        else:
            return None
        if not datetime(2015, 1, 1, tzinfo=timezone.utc) <= moment <= datetime.now(timezone.utc) + timedelta(days=1):
            return None
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def saved_capability(db, account_id, rid, feedback_id):
    unknown = {"confirmed": False, "action_enabled": False}
    if not rid or not feedback_id:
        return unknown
    row = db.scalar(select(InternalWbObservation).where(
        InternalWbObservation.account_id == account_id,
        InternalWbObservation.source_key == SOURCE,
        InternalWbObservation.host == HOST,
        InternalWbObservation.path == PATH + quote(rid, safe=""),
        InternalWbObservation.method == "GET",
    ).order_by(func.coalesce(InternalWbObservation.last_observed_at, InternalWbObservation.observed_at).desc(),
               InternalWbObservation.id.desc()).limit(1))
    if not row:
        return unknown
    try:
        body = json.loads(row.response_json)
        data = body.get("data") if isinstance(body, dict) and body.get("error") is False else None
        review = data.get("feedback") if isinstance(data, dict) else None
        info = review.get("feedbackInfo") if isinstance(review, dict) else None
        if (not isinstance(info, dict) or info.get("rid") != rid or review.get("id") != feedback_id
                or type(data.get("canRequestChildFeedback")) is not bool):
            return unknown
        return {"confirmed": True, "action_enabled": False,
                "allowed_when_observed": data["canRequestChildFeedback"],
                "has_child": data.get("hasChildFeedback") if type(data.get("hasChildFeedback")) is bool else None,
                "observed_at": (row.last_observed_at or row.observed_at).isoformat()}
    except (ValueError, TypeError):
        return unknown
