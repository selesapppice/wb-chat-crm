"""Observed WB answer state. Absence of a field in a partial Seller capture proves nothing."""

from datetime import timezone
import json

LIST_FILTER_KEY = "_crm_feedback_list_answered"
EVIDENCE_KEY = "_crm_review_answer_evidence"


def has_text(value):
    return isinstance(value, str) and bool(value.strip())


def _complete_official_null(raw):
    """A processed list can include reviews with no reply. Require the full content fields."""
    grade = raw.get("productValuation")
    required = {"text", "pros", "cons", "photoLinks", "video", "bables", "answer"}
    return (type(grade) is int and 1 <= grade <= 5 and required <= raw.keys()
            and raw["answer"] is None and raw.get("isAnswered", False) is False
            and all(raw[k] is None or isinstance(raw[k], str) for k in ("text", "pros", "cons"))
            and all(raw[k] is None or isinstance(raw[k], list) for k in ("photoLinks", "bables"))
            and (raw["video"] is None or isinstance(raw["video"], (dict, list))))


def _only_stars(raw):
    return (_complete_official_null(raw)
            and all(raw[k] is None or not raw[k].strip()
                    for k in ("text", "pros", "cons"))
            and all(raw[k] is None or raw[k] == [] for k in ("photoLinks", "video", "bables")))


def _other_content(row, raw):
    if any(has_text(getattr(row, name, None)) for name in ("current_text", "current_pros", "current_cons")):
        return True
    if getattr(row, "rating", None) and raw.get("productValuation") not in (None, row.rating):
        return True
    media = getattr(row, "media_json", None)
    if media:
        try:
            parsed = json.loads(media) if isinstance(media, str) else media
            return not isinstance(parsed, dict) or any(parsed.values())
        except ValueError:
            return True
    return False


def official_answer_observation(raw):
    """The WB list filter is 'processed', which also includes ratings without reviews."""
    if _only_stars(raw):
        return "rating_only"
    signals = {raw["isAnswered"]} if type(raw.get("isAnswered")) is bool else set()
    if raw.get(LIST_FILTER_KEY) is False:
        signals.add(False)
    answer = raw.get("answer")
    if "answer" in raw and answer is None:
        if raw.get(LIST_FILTER_KEY) is True and not _complete_official_null(raw):
            return "unknown"
        signals.add(False)
    if isinstance(answer, dict) and has_text(answer.get("text")):
        signals.add(True)
    if len(signals) > 1:
        return "unknown"
    if signals:
        return "answered" if True in signals else "unanswered"
    if raw.get(LIST_FILTER_KEY) is True:
        return "unknown"
    return None


def _official(raw):
    if raw.get("_official_source") == "wb_feedback_api":
        return True
    # Distinguish old full official rows from top-level Seller-only captures.
    return (isinstance(raw.get("productDetails"), dict) and "productValuation" in raw
            and "productInfo" not in raw and "feedbackInfo" not in raw)


def seller_answer_observation(raw):
    answer = raw.get("answer")
    text = isinstance(answer, dict) and has_text(answer.get("answerText"))
    if type(raw.get("isAnswered")) is bool:
        if text and raw["isAnswered"] is False:
            return "unknown"
        return "answered" if raw["isAnswered"] else "unanswered"
    return "answered" if text else None


def review_answer_state(row, raw):
    from .review_f12 import review_raw

    raw = review_raw(raw)
    explicit = raw.get(EVIDENCE_KEY)
    if isinstance(explicit, dict) and explicit.get("source") in {"official", "seller_internal_fetch", "retained_snapshot"}:
        # Older imports combined the list filter and answer:null into 'unknown'.
        # Read the saved WB fields in place without rewriting source JSON or history.
        if explicit.get("state") == "rating_only":
            return "unknown" if _other_content(row, raw) else "rating_only"
        if (explicit.get("source") == "official" and explicit.get("state") == "unknown"
                and _official(raw) and _complete_official_null(raw)
                and not any(getattr(row, name, None) for name in
                            ("seller_answer_text", "seller_answer_status", "seller_answer_updated_at"))):
            if _only_stars(raw):
                return "unknown" if _other_content(row, raw) else "rating_only"
            product = raw.get("productDetails")
            if (raw.get("_official_source") == "wb_feedback_api" and has_text(raw.get("id"))
                    and raw["id"] == getattr(row, "feedback_id", None)
                    and isinstance(product, dict) and product.get("nmId")
                    and str(product["nmId"]) == str(getattr(row, "nm_id", None))
                    and (any(has_text(raw[k]) for k in ("text", "pros", "cons"))
                         or any(raw[k] for k in ("photoLinks", "video", "bables")))):
                return "unanswered"
        if explicit.get("state") in {"answered", "unanswered", "unknown"}:
            return explicit["state"]
    answer = raw.get("answer")
    text = has_text(getattr(row, "seller_answer_text", None)) or (
        isinstance(answer, dict) and any(has_text(answer.get(key)) for key in ("text", "answerText")))
    observed = official_answer_observation(raw) if _official(raw) else seller_answer_observation(raw)
    if observed == "rating_only" and (_other_content(row, raw) or text):
        return "unknown"
    if text and observed == "unanswered":
        # Older dual-source rows did not record which observation was last.
        return "unknown"
    return observed or ("answered" if text else "unknown")


def review_answer_text_current(row, raw):
    """An old saved reply can outlive a change to the answer state."""
    from .review_f12 import review_raw

    raw = review_raw(raw)
    if review_answer_state(row, raw) != "answered":
        return False
    explicit = raw.get(EVIDENCE_KEY)
    if isinstance(explicit, dict) and type(explicit.get("text_confirmed")) is bool:
        return explicit["text_confirmed"]
    answer = raw.get("answer")
    if isinstance(answer, dict) and any(has_text(answer.get(k)) for k in ("text", "answerText")):
        return True
    return has_text(getattr(row, "seller_answer_text", None))


def answer_signature(row):
    stamp = row.seller_answer_updated_at
    if stamp and stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    from .review_f12 import review_raw
    raw = review_raw(row.raw_json)
    return (review_answer_state(row, raw), row.seller_answer_text, row.seller_answer_status, stamp,
            review_answer_text_current(row, raw))
