"""Local evidence for a review card. Reviews, orders and returns are cabinet-scoped."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from sqlalchemy import case, func, or_, select, tuple_
from sqlalchemy.orm import Session

from .customer_media import gallery, review_media

from .models import (
    OfficialOrderFeedSnapshot, OrderSnapshot, ReturnHistorySnapshot,
    ReturnSnapshot, ReviewSnapshot, ReviewVersion,
)
from .review_answer_evidence import has_text, review_answer_state, review_answer_text_current
from .review_f12 import F12_KEY, f12_projection, original_content, review_raw, review_text, valid_feedback_id


def _iso(value):
    return value.isoformat() if value is not None else None


def _known(*values):
    return next((value for value in values if value is not None), None)


def review_response_display(row: ReviewSnapshot, data: dict) -> dict:
    """Keep a retained reply available without claiming it is still visible in WB."""
    state = review_answer_state(row, data)
    answer = review_raw(data.get("answer"))
    saved = next((value for value in (row.seller_answer_text, answer.get("text"), answer.get("answerText"))
                  if has_text(value)), None)
    current = state == "answered" and review_answer_text_current(row, data)
    stamp = _iso(row.seller_answer_updated_at)
    return {
        "answer_state": state,
        "seller_answer": saved if current else None,
        "seller_answer_updated_at": stamp if current and saved else None,
        "previous_seller_answer": saved if not current else None,
        "previous_seller_answer_updated_at": stamp if not current and saved else None,
    }


def _rating(value):
    return value if type(value) is int and 1 <= value <= 5 else None


def _rating_exclusion(info):
    """Keep distinct WB values across the singular and list forms of the same field."""
    codes = []
    singular = info.get("excludeFromRating")
    plural = info.get("excludedFromRating")
    for raw in (singular, plural):
        for value in (raw if isinstance(raw, list) else [raw]):
            if value is None or value is False or value in ({}, []) or (isinstance(value, str) and not value.strip()):
                continue
            if value not in codes:
                codes.append(value)
    if len(codes) == 1 and codes[0] in (singular, plural):
        return codes[0]
    return codes or None


def _versions_at_ends(db: Session, review_ids: list[int], *, latest: bool):
    order = (ReviewVersion.captured_at, ReviewVersion.id)
    if latest:
        order = tuple(column.desc() for column in order)
    # One indexed lookup per review. Intermediate revisions stay in storage.
    version_id = select(ReviewVersion.id).where(
        ReviewVersion.review_id == ReviewSnapshot.id,
    ).order_by(*order).limit(1).correlate(ReviewSnapshot).scalar_subquery()
    ids = select(version_id).select_from(ReviewSnapshot).where(ReviewSnapshot.id.in_(review_ids))
    return {row.review_id: row for row in db.scalars(select(ReviewVersion).where(ReviewVersion.id.in_(ids)))}


def _first_version(row: ReviewSnapshot, raw: dict, first: ReviewVersion | None):
    original = original_content(raw)
    if any(value is not None for value in original.values()):
        return {"kind": "wb_original", "observed_at": None, **original}
    if first is not None:
        return {"kind": "first_seen", "observed_at": _iso(first.captured_at), "rating": _rating(first.rating),
                "text": first.text, "pros": first.pros, "cons": first.cons}
    # Legacy snapshots can retain the first copy without a version row. They do
    # not store the rating of that copy. The current rating may have changed.
    saved = {"text": row.original_text, "pros": row.original_pros, "cons": row.original_cons}
    available = any(value is not None for value in saved.values())
    return {"kind": "first_seen" if available else "unavailable",
            "observed_at": _iso(row.first_seen_at) if available else None, "rating": None, **saved}


def _current_version(row: ReviewSnapshot, raw: dict, last: ReviewVersion | None):
    # Old captures stored the complete Fetch item directly. The snapshot is the
    # merged current state even after a return to a previously recorded version.
    info = review_raw(raw.get("feedbackInfo"))
    seller = f12_projection(raw) or {}
    return {
        "kind": "current", "observed_at": _iso(row.last_seen_at),
        "rating": _known(_rating(row.rating), _rating(raw.get("productValuation")),
                         _rating(seller.get("valuation")), _rating(last.rating) if last else None),
        "text": _known(row.current_text, review_text(raw, "text", "reviewText", "feedbackText"),
                       review_text(info, "feedbackText"), last.text if last else None),
        "pros": _known(row.current_pros, review_text(raw, "pros", "advantages"),
                       review_text(info, "feedbackTextPros"), last.pros if last else None),
        "cons": _known(row.current_cons, review_text(raw, "cons", "disadvantages"),
                       review_text(info, "feedbackTextCons"), last.cons if last else None),
    }


def _rid_values(row: ReviewSnapshot, raw: dict):
    from .return_links import RID

    f12 = f12_projection(raw) or {}
    candidates = (row.rid, *(raw.get(key) for key in RID), f12.get("rid"),
                  review_raw(f12.get("feedbackInfo")).get("rid"))
    return {str(value) for value in candidates if type(value) in (str, int) and str(value).strip()}


def _article_values(row: ReviewSnapshot, raw: dict):
    seller = f12_projection(raw) or {}
    product = review_raw(seller.get("productInfo"))
    articles = [row.nm_id, seller.get("rid_nm_id"), product.get("wbArticle")]
    for source in (raw, review_raw(raw.get("productDetails")), product):
        articles.extend(source.get(key) for key in ("nmId", "nmID", "nm_id"))
    return {str(value) for value in articles if type(value) in (str, int) and str(value).strip()}


def matches_review_order(row: ReviewSnapshot, raw: dict, rid: str, article: str | None):
    """Check all saved sources before accepting an independently established order link."""
    articles = _article_values(row, raw)
    if article:
        articles.add(str(article))
    return (len(articles) <= 1 and not _rid_values(row, raw) - {rid}
            and raw.get("id") in (None, row.feedback_id))


def _rid(row: ReviewSnapshot, raw: dict):
    ids = _rid_values(row, raw)
    return ids.pop() if len(ids) == 1 else None


def _consistent_pair(rows, raw):
    articles, rids = set(), set()
    for row in rows:
        data = raw[row.id]
        if data.get("id") not in (None, row.feedback_id):
            return False
        if any(value not in (None, "") and not valid_feedback_id(value)
               for value in (data.get("parentFeedbackId"), data.get("childFeedbackId"))):
            return False
        articles.update(_article_values(row, data))
        rids.update(_rid_values(row, data))
    return len(articles) <= 1 and len(rids) <= 1


def _edge_rows(db, account):
    snapshot = ReviewSnapshot
    valid = case((func.json_valid(snapshot.raw_json) == 1, snapshot.raw_json), else_="{}")
    parent = func.json_extract(valid, "$.parentFeedbackId")
    child = func.json_extract(valid, "$.childFeedbackId")
    fetch_source = func.json_extract(valid, f"$.{F12_KEY}.source")
    fetch_parent = func.json_extract(valid, f"$.{F12_KEY}.parentFeedbackId")
    fetch_child = func.json_extract(valid, f"$.{F12_KEY}.childFeedbackId")
    edges = select(snapshot.feedback_id, parent, child, fetch_source, fetch_parent, fetch_child).where(
        snapshot.account_id == account,
        or_(parent.is_not(None), child.is_not(None), fetch_parent.is_not(None), fetch_child.is_not(None)),
    )
    return [tuple(row) for row in db.execute(edges)]


def _account_edges(db, account):
    """Cache links per cabinet to avoid scanning all review JSON on every page."""
    from .response_cache import get_or_compute
    from .review_units import REVIEW_CACHE_SECONDS, review_revision
    return get_or_compute(db, ("review_edges", account), [account], lambda: _edge_rows(db, account),
                          ttl=REVIEW_CACHE_SECONDS, current=review_revision(db, account))


def _linked_pairs(db, rows, raw):
    """Resolve unambiguous original/supplement pairs before loading their contents."""
    snapshot = ReviewSnapshot
    # Read just the explicit edges, including those outside the current page.
    # This catches another review claiming the same parent, and incoming-only links.
    parents, children = defaultdict(set), defaultdict(set)
    for account in {row.account_id for row in rows}:
        for own, parent_id, child_id, source, seller_parent, seller_child in _account_edges(db, account):
            sources = [(parent_id, child_id)]
            if source == "seller_internal_fetch":
                sources.append((seller_parent, seller_child))
            for parent_id, child_id in sources:
                if valid_feedback_id(parent_id):
                    children[account, parent_id].add(own)
                    parents[account, own].add(parent_id)
                if valid_feedback_id(child_id):
                    children[account, own].add(child_id)
                    parents[account, child_id].add(own)

    candidates = {}
    available = {(row.account_id, row.feedback_id): row for row in rows}
    needed = set()
    for account, own in available:
        incoming, outgoing = parents[account, own], children[account, own]
        if len(incoming) + len(outgoing) != 1:
            continue
        original, supplement = (next(iter(incoming)), own) if incoming else (own, next(iter(outgoing)))
        if (children[account, original] != {supplement} or parents[account, supplement] != {original}
                or parents[account, original] or children[account, supplement]):
            continue
        pair = ((account, original), (account, supplement))
        candidates[account, own] = pair
        needed.update(pair)
    missing = needed - available.keys()
    if missing:
        for row in db.scalars(select(snapshot).where(tuple_(snapshot.account_id, snapshot.feedback_id).in_(missing))):
            available[row.account_id, row.feedback_id] = row
            raw[row.id] = review_raw(row.raw_json)
    result = {}
    for own, (parent_key, child_key) in candidates.items():
        if parent_key in available and child_key in available:
            pair = available[parent_key], available[child_key]
            if _consistent_pair(pair, raw):
                result[available[own].id] = pair
    return result


def _has_content(version):
    return version["rating"] is not None or any(
        (version[field] or "").strip() for field in ("text", "pros", "cons")
    )


def _related(db: Session, keys: set[tuple[str, str]]):
    orders, returns, history = {}, defaultdict(list), defaultdict(list)
    if not keys:
        return orders, returns, history

    for row in db.scalars(select(OfficialOrderFeedSnapshot).where(
        tuple_(OfficialOrderFeedSnapshot.account_id, OfficialOrderFeedSnapshot.srid).in_(keys)
    )):
        orders[row.account_id, row.srid] = {
            "rid": row.srid, "order_id": None, "status": row.status, "order_date": row.created_at_wb,
            "order_price": None, "currency": None, "source": "order_feed_api",
        }
    for row in db.scalars(select(OrderSnapshot).where(
        tuple_(OrderSnapshot.account_id, OrderSnapshot.rid).in_(keys)
    )):
        prior = orders.get((row.account_id, row.rid), {})
        raw = review_raw(row.raw_json)
        # Older Marketplace snapshots store unconverted raw prices. Chat
        # snapshots also historically used RUB when WB omitted the currency.
        price = row.order_price if row.source == "chat" else None
        currency = _known(raw.get("priceCurrency"), raw.get("currency")) if raw else row.currency
        orders[row.account_id, row.rid] = {
            "rid": row.rid, "order_id": row.order_id, "status": _known(row.status, prior.get("status")),
            "order_date": _known(_iso(row.order_date), prior.get("order_date")),
            "order_price": price, "currency": str(currency) if price is not None and currency else None,
            "source": row.source,
        }
    for row in db.scalars(select(ReturnSnapshot).where(
        tuple_(ReturnSnapshot.account_id, ReturnSnapshot.rid).in_(keys)
    ).order_by(ReturnSnapshot.refreshed_at.desc(), ReturnSnapshot.id.desc())):
        returns[row.account_id, row.rid].append({
            "request_number": row.request_number, "status": row.status, "source": row.source,
        })
    for row in db.scalars(select(ReturnHistorySnapshot).where(
        tuple_(ReturnHistorySnapshot.account_id, ReturnHistorySnapshot.rid).in_(keys)
    ).order_by(ReturnHistorySnapshot.event_date.desc(), ReturnHistorySnapshot.id.desc())):
        raw = review_raw(row.raw_json)
        currency = _known(raw.get("currencyCode"), raw.get("currency")) if raw else row.currency
        history[row.account_id, row.rid].append({
            "event_date": _iso(row.event_date), "amount": row.amount, "currency": str(currency) if currency else None,
        })
    return orders, returns, history


def _pair_media(pair, raw):
    """Expose the gallery of a confirmed pair using each file's own review URL."""
    files, seen = [], set()
    for member in pair:
        media = review_media(member, raw[member.id])
        for item in gallery(media.get("photos"), media.get("video")):
            file = item.view(member, "review")
            key = file.get("original_url") or file.get("url")
            if key and key not in seen:
                files.append(file)
                seen.add(key)
    return files


def review_details(db: Session, rows: list[ReviewSnapshot], *,
                   chat_order: tuple[str, str | None] | None = None) -> dict[int, dict[str, Any]]:
    if not rows:
        return {}
    raw = {row.id: review_raw(row.raw_json) for row in rows}
    if chat_order:
        rows = [row for row in rows if row.rid == chat_order[0]
                and matches_review_order(row, raw[row.id], *chat_order)]
        if not rows:
            return {}
    pairs = _linked_pairs(db, rows, raw)
    keys = {row.id: (row.account_id, _rid(row, raw[row.id])) for row in rows}
    orders, returns, history = _related(db, {key for key in keys.values() if key[1]})
    first = _versions_at_ends(db, [row.id for row in rows], latest=False)
    last = _versions_at_ends(db, list(raw), latest=True)
    details = {}
    for row in rows:
        data, key = raw[row.id], keys[row.id]
        media = review_media(row, data)
        files = [item.view(row, "review") for item in gallery(media.get("photos"), media.get("video"))]
        selected = _current_version(row, data, last.get(row.id))
        current = selected
        original = _first_version(row, data, first.get(row.id))
        role = None
        seller = f12_projection(data) or {}
        seller_info = review_raw(seller.get("feedbackInfo"))
        complaint = review_raw(review_raw(seller.get("supplierComplaints")).get("feedbackComplaint"))
        if any(valid_feedback_id(sample.get("parentFeedbackId")) for sample in (data, seller)):
            role = "supplement"
        elif any(valid_feedback_id(sample.get("childFeedbackId")) for sample in (data, seller)):
            role = "original"
        if row.id in pairs and (not chat_order or all(
                matches_review_order(member, raw[member.id], *chat_order) for member in pairs[row.id])):
            parent, child = pairs[row.id]
            role = "original" if parent.id == row.id else "supplement"
            parent_copy = _current_version(parent, raw[parent.id], last.get(parent.id))
            child_copy = _current_version(child, raw[child.id], last.get(child.id))
            if _has_content(parent_copy) and _has_content(child_copy):
                original = {**parent_copy, "kind": "wb_original", "source_feedback_id": parent.feedback_id,
                            "published_at": _iso(parent.review_created_at)}
                current = {**child_copy, "source_feedback_id": child.feedback_id,
                           "published_at": _iso(child.review_created_at)}
                if chat_order:
                    files = _pair_media((parent, child), raw)
        details[row.id] = {
            "first_version": original, "current_version": current, "feedback_role": role,
            "complaint_status_raw": review_text(complaint, "status") or None,
            "rating_exclusion_raw": _rating_exclusion(seller_info),
            "text": selected["text"], "pros": selected["pros"], "cons": selected["cons"], "rating": selected["rating"],
            **review_response_display(row, data),
            "was_viewed": data.get("wasViewed") if isinstance(data.get("wasViewed"), bool) else None,
            "media": media, "rid": key[1], "order": orders.get(key),
            "media_files": files,
            "returns": returns.get(key, []), "return_history": history.get(key, []),
        }
    return details
