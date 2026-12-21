"""Paginated views of saved WB reviews and their cabinet-scoped products."""
from __future__ import annotations

import re
from collections import namedtuple
from datetime import date, datetime, time, timezone
from hashlib import sha256
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import case, func, or_, select, tuple_
from sqlalchemy.orm import Session

from .models import ProductSnapshot, ReviewSnapshot
from .order_feed_adapter import safe_product_photo
from .review_answer_evidence import review_answer_state
from .review_f12 import f12_projection, review_raw


MOSCOW = ZoneInfo("Europe/Moscow")
STATUS_LABELS = {
    "visible": "Виден",
    "temporarily_hidden": "Временно скрыт",
    "deleted_by_user": "Удалён пользователем",
    "unpublished": "Снят с публикации",
    "excluded": "Исключён из рейтинга",
    "complaint_approved": "Жалоба одобрена",
    "other": "Другой статус WB",
    "unknown": "Статус не определён",
}


def _text(data, key):
    value = data.get(key) if isinstance(data, dict) else None
    if type(value) not in (str, int, float):
        return None
    return str(value).strip() or None


def product_fields(raw: dict, card: dict) -> dict:
    seller = (f12_projection(raw) or {}).get("productInfo")
    official = raw.get("productDetails")
    seller_name, seller_article = _text(seller, "name"), _text(seller, "supplierArticle")
    official_name = _text(official, "productName") or _text(official, "name")
    official_article = _text(official, "supplierArticle")
    card_name, card_article = _text(card, "title"), _text(card, "vendor_code")
    if card_name == "Товар не определён":
        card_name = None
    source = None
    if seller_name or seller_article:
        source = "seller_internal_fetch"
    elif official_name or official_article:
        source = "official"
    elif card_name or card_article:
        source = "product_snapshot"
    return {
        "product_name": seller_name or official_name or card_name,
        "supplier_article": seller_article or official_article or card_article,
        "photo_url": safe_product_photo(card.get("photo_url")),
        "product_source": source,
    }


def product_cards(db: Session, keys) -> dict:
    keys = {(account_id, nm_id) for account_id, nm_id in keys if nm_id}
    if not keys:
        return {}
    product = ProductSnapshot
    rows = db.execute(select(product.account_id, product.nm_id, product.card_json).where(
        tuple_(product.account_id, product.nm_id).in_(keys),
    ))
    return {(account, nm_id): review_raw(raw) for account, nm_id, raw in rows}


def product_cover(row, article, card):
    """Only the main listing image for this exact article. Never use buyer attachments."""
    url = card.get("photo_url")
    if (not row.id or not isinstance(article, str) or not re.fullmatch(r"[1-9][0-9]{0,14}", article)
            or not isinstance(url, str) or len(url) > 500
            or any(str(card[k]) != article for k in ("nm_id", "nmId", "nmID") if card.get(k) is not None)):
        return None
    nm = int(article)
    if not re.fullmatch(
        r"https://(?:basket-[0-9]+\.wbbasket\.ru|mow-basket-cdn-[0-9]+\.geobasket\.ru)"
        rf"/vol{nm // 100000}/part{nm // 1000}/{article}/images/[a-zA-Z0-9_-]+/1\.(?:webp|jpe?g|png)", url
    ):
        return None
    # Reviews and claims for one article share the cached photo. The media route rechecks the
    # requested record, article, cabinet and current URL on every read, including hits.
    key = sha256(f"cover-v1\0{row.account_id}\0{url}".encode()).hexdigest()
    return key, url


def product_cover_path(row, card, source):
    cover = product_cover(row, row.nm_id, card)
    return f"/api/media/{row.account_id}/{source}/{row.id}/{cover[0]}" if cover else None


def _folded(*fields):
    return " ".join(str(value or "") for value in fields).casefold()


def _review_product_field(raw, field):
    return product_fields(review_raw(raw), {})[field]


def _product_terms(raw, card):
    fields = product_fields(review_raw(raw), review_raw(card))
    return _folded(fields["product_name"], fields["supplier_article"])


# Use the same evidence as the badge, including retained answers and legacy WB rows.
_AnswerFields = namedtuple("_AnswerFields", (
    "feedback_id", "nm_id", "rating", "current_text", "current_pros", "current_cons",
    "media_json", "seller_answer_text", "seller_answer_status", "seller_answer_updated_at",
))


def _answer_state(raw, *values):
    return review_answer_state(_AnswerFields(*values), raw)


def _register_search(db: Session):
    # SQLite's built-in lower() handles only ASCII. Keep Unicode casefold and
    # the same legacy/official WB field provenance used by the review cards.
    connection = db.connection()
    if not connection.info.get("crm_review_search"):
        sqlite = connection.connection.driver_connection
        sqlite.create_function("crm_folded", -1, _folded, deterministic=True)
        sqlite.create_function("crm_product_terms", 2, _product_terms, deterministic=True)
        sqlite.create_function("crm_review_field", 2, _review_product_field, deterministic=True)
        sqlite.create_function("crm_review_answer", len(_AnswerFields._fields) + 1, _answer_state, deterministic=True)
        connection.info["crm_review_search"] = True


def _status():
    row = ReviewSnapshot
    return case((row.status_explicit.is_(True), func.coalesce(row.status_code, "unknown")), else_="unknown")


def status_options(db, account_ids):
    from .response_cache import get_or_compute
    from .review_units import REVIEW_CACHE_SECONDS, review_revision
    codes = set()
    for account in account_ids:
        codes |= get_or_compute(
            db, ("review_status_codes", account), [account],
            lambda account=account: frozenset(db.scalars(
                select(_status()).where(ReviewSnapshot.account_id == account).distinct())),
            ttl=REVIEW_CACHE_SECONDS, current=review_revision(db, account))
    return [{"value": code, "label": label} for code, label in STATUS_LABELS.items() if code in codes]


def review_conditions(db, account_ids, rating, q, nm_id, date_from, date_to, status, answer_state=""):
    row = ReviewSnapshot
    predicates = [row.account_id.in_(account_ids)]
    if rating is not None:
        predicates.append(row.rating == rating)
    if nm_id.strip():
        predicates.append(row.nm_id == nm_id.strip())
    if status:
        if status not in STATUS_LABELS:
            raise HTTPException(422, "Неизвестный статус отзыва WB")
        predicates.append(_status() == status)
    if answer_state:
        if answer_state not in {"answered", "unanswered", "rating_only", "unknown"}:
            raise HTTPException(422, "Неизвестный статус ответа на отзыв")
        _register_search(db)
        fields = [getattr(row, name) for name in _AnswerFields._fields]
        predicates.append(func.crm_review_answer(row.raw_json, *fields) == answer_state)
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "Дата начала позже даты окончания")
    if date_from or date_to:
        predicates.append(row.review_created_at.is_not(None))
    if date_from and date_from != date.min:
        start = datetime.combine(date_from, time.min, MOSCOW).astimezone(timezone.utc)
        predicates.append(row.review_created_at >= start)
    if date_to:
        end = datetime.combine(date_to, time.max, MOSCOW).astimezone(timezone.utc)
        predicates.append(row.review_created_at <= end)

    needle = q.strip().casefold()
    if needle:
        _register_search(db)
        text_match = func.instr(func.crm_folded(
            row.nm_id, row.feedback_id, row.current_text, row.current_pros, row.current_cons,
        ), needle) > 0
        # A product can have its name/article on just one of its reviews. A
        # product search selects all filtered reviews of that exact cabinet/SKU.
        product = ProductSnapshot
        from_reviews = select(row.account_id, row.nm_id).where(
            row.account_id.in_(account_ids), row.nm_id.is_not(None),
            func.instr(func.crm_product_terms(row.raw_json, None), needle) > 0,
        )
        from_cards = select(product.account_id, product.nm_id).where(
            product.account_id.in_(account_ids), func.instr(func.crm_product_terms(None, product.card_json), needle) > 0,
        )
        predicates.append(or_(text_match, tuple_(row.account_id, row.nm_id).in_(from_reviews.union_all(from_cards))))
    return predicates


def review_page(db, conditions, page, page_size):
    row = ReviewSnapshot
    total = db.scalar(select(func.count()).select_from(row).where(*conditions))
    offset = (page - 1) * page_size
    if offset >= total:
        return total, []
    order = (row.updated_at.desc(), row.id.desc())
    # Selecting whole rows made SQLite scan the table (0.4 s); the ids come from the index.
    ids = select(row.id).where(*conditions).order_by(*order).limit(page_size).offset(offset)
    rows = db.scalars(select(row).where(row.id.in_(ids)).order_by(*order)).all()
    return total, rows


def seller_feedback_page(rows, account_id, nm_id, window, sample, page, page_size):
    if sample == "G":
        rows = [row for row in rows if row["counted"]]
    rows.sort(key=lambda row: (row["published_at"] is not None, row["published_at"], row["feedback_id"]), reverse=True)
    total = len(rows)
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages)
    start = (page - 1) * page_size
    items = []
    for row in rows[start:start + page_size]:
        query = urlencode({"section": "reviews", "account_id": account_id, "feedback_id": row["feedback_id"]})
        items.append({"account_id": account_id, "nm_id": nm_id, "feedback_id": row["feedback_id"],
                      "published_at": row["published_at"], "rating": row["rating"], "counted": row["counted"],
                      "href": "/workspace?" + query})
    return {"account_id": account_id, "nm_id": nm_id, "sample": sample, "date_from": window.start,
            "date_to": window.end, "timezone": "Europe/Moscow", "source": "seller_internal_fetch",
            "page": page, "page_size": page_size, "pages": pages, "has_more": page < pages,
            "total": total, "items": items}


def product_page(db, conditions, page, page_size):
    row = ReviewSnapshot
    groups = select(
        row.account_id, row.nm_id, func.max(row.id).label("id"), func.count().label("review_count"),
        func.max(row.updated_at).label("last_updated"),
    ).where(*conditions, func.trim(row.nm_id) != "").group_by(row.account_id, row.nm_id)
    total = db.scalar(select(func.count()).select_from(groups.subquery()))
    offset = (page - 1) * page_size
    if offset >= total:
        return total, []
    _register_search(db)
    groups = groups.subquery()
    visible = select(groups).order_by(
        groups.c.last_updated.desc(), groups.c.account_id, groups.c.nm_id,
    ).limit(page_size).offset(offset).subquery()

    def latest_field(key):
        value = func.crm_review_field(row.raw_json, key)
        return select(value).where(
            row.account_id == visible.c.account_id, row.nm_id == visible.c.nm_id, value.is_not(None),
        ).order_by(row.updated_at.desc(), row.id.desc()).limit(1).correlate(visible).scalar_subquery().label(key)

    rows = db.execute(select(
        visible, latest_field("product_name"), latest_field("supplier_article"),
    ).order_by(visible.c.last_updated.desc(), visible.c.account_id, visible.c.nm_id)).all()
    cards = product_cards(db, ((item.account_id, item.nm_id) for item in rows))
    items = []
    for item in rows:
        source = cards.get((item.account_id, item.nm_id), {})
        card = product_fields({}, source)
        items.append({
            "product_cover": product_cover_path(item, source, "review"),
            "account_id": item.account_id, "nm_id": item.nm_id, "review_count": item.review_count,
            "product_name": item.product_name or card["product_name"],
            "supplier_article": item.supplier_article or card["supplier_article"], "photo_url": card["photo_url"],
        })
    return total, items
