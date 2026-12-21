"""Period-correct Seller F/G observations and the separate sample of saved WB reviews."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timezone

from fastapi import HTTPException
from sqlalchemy import String, case, cast, func, literal, or_, select, union_all

from .models import ProductSnapshot, ReviewSnapshot, SellerFeedbackHistory, SellerFeedbackSnapshot
from .product_result_store import attach_metrics
from .report_periods import MOSCOW
from .review_catalog import product_fields
from .review_f12 import f12_projection, review_raw
from .seller_feedback_fg import has_exclusion_value
from .seller_feedback_repository import read_counted_stars


SCOPE = ("F и G — накопительные числа из последнего полного обхода Seller в выбранном периоде для каждого кабинета "
         "и артикула. Выборка содержит сохранённые отзывы Seller по дате публикации WB в Москве. Из отзывов с одним "
         "RID учитывается последняя публикация. Для G нужна оценка от 1 до 5 без явного исключения. Отзывы без даты "
         "публикации включаются только за всё время. Каталог показывает известные CRM артикулы.")


def valid_article(value):
    return isinstance(value, str) and 0 < len(value) <= 80 and value.isascii() and value.isdecimal() and value[0] != "0"


def _utc(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _day(value):
    dt = _utc(value)
    if dt is None:
        return None
    try:
        return dt.astimezone(MOSCOW).date()
    except OverflowError:
        return None


def _in_period(window, day):
    if window.start is None and window.end is None:
        return True
    return day is not None and (window.start is None or day >= window.start) and (window.end is None or day <= window.end)


def _fold(value):
    return " ".join(value.casefold().split()) if isinstance(value, str) else ""


def _text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def _seller_articles(product):
    return {str(product[k]) for k in ("nmId", "wbArticle") if type(product.get(k)) in (str, int) and product[k] != ""}


def _rid(value):
    return str(value).strip() if type(value) in (str, int) and value else ""


def _published(raw, row):
    # Keep the original instant when the older SQLite row discarded an explicit WB offset.
    reported = raw.get("createdDate")
    if raw.get("id") in (None, row.feedback_id):
        if isinstance(reported, str):
            try:
                dt = datetime.fromisoformat(reported.replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    return _utc(dt)
            except (ValueError, OverflowError):
                pass
        if type(reported) in (float, int):
            try:
                return datetime.fromtimestamp(reported / 1000 if abs(reported) > 10_000_000_000 else reported, timezone.utc)
            except (ValueError, OSError, OverflowError):
                pass
    return _utc(row.review_created_at)


def _review_rows(db, accounts, article):
    r = ReviewSnapshot
    query = select(r.id, r.account_id, r.nm_id, r.feedback_id, r.rid, r.review_created_at, r.last_seen_at,
                   r.raw_json).where(r.account_id.in_(accounts))
    if article is not None:
        # Older Seller captures sometimes have the WB article only in the stored projection.
        raw = case((func.json_valid(r.raw_json), r.raw_json), else_="{}")
        aliases = [cast(func.json_extract(raw, prefix + field), String) == article
                   for prefix in ("$._f12_observation.productInfo.", "$.productInfo.") for field in ("wbArticle", "nmId")]
        query = query.where(or_(r.nm_id == article, (or_(r.nm_id.is_(None), r.nm_id == "")) & or_(*aliases)))
    return db.execute(query.execution_options(yield_per=256))


def _reviews(db, accounts, window, article=None, *, collect_products=False, legacy_totals=False):
    products, saved_ids, candidates = {}, defaultdict(set), {}
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    for row in _review_rows(db, accounts, article):
        raw = review_raw(row.raw_json)
        seller = f12_projection(raw, legacy_observed_at=row.last_seen_at) or {}
        product = review_raw(seller.get("productInfo"))
        seller_skus = _seller_articles(product)
        sku = row.nm_id or (next(iter(seller_skus)) if len(seller_skus) == 1 else None)
        if not valid_article(sku) or (article is not None and sku != article):
            continue
        key = (row.account_id, sku)
        info = review_raw(seller.get("feedbackInfo"))
        published = _published(raw, row)
        # A conflicting article cannot attribute this Seller observation to either product.
        matching = not seller_skus or seller_skus == {sku}
        if collect_products:
            metadata = products.setdefault(key, {"names": {}, "categories": {}})
            official = review_raw(raw.get("productDetails"))
            name = product_fields(raw, {})["product_name"] if matching else _text(official.get("productName"))
            category = (_text(product.get("category")) if matching else None) or _text(official.get("subjectName"))
            if name:
                metadata["names"].setdefault(_fold(name), name)
            if category:
                metadata["categories"].setdefault(_fold(category), category)
        if legacy_totals and _in_period(window, _day(published)):
            rid = _rid(row.rid) or (_rid(info.get("rid")) if matching else "")
            saved_ids[key].add(("rid", rid) if rid else ("feedback", row.feedback_id))
        # Backfilling an order number is not an observation of rating eligibility.
        if ("rid_observed_at" in seller and seller.get("valuation") is None
                and not (set(info) - {"rid"}) and not (set(product) - {"nmId"})):
            continue
        if not matching or not seller or not (product or info or seller.get("valuation") is not None):
            continue
        seller_rid = _rid(info.get("rid")) if "rid" in info else _rid(seller.get("rid"))
        identity = (*key, "rid", seller_rid) if seller_rid else (*key, "feedback", row.feedback_id)
        rank = (published or oldest, _utc(seller.get("observed_at")) or oldest, row.id)
        previous = candidates.get(identity)
        if previous is not None and previous[0] >= rank:
            continue
        rating = seller.get("valuation")
        rating = rating if type(rating) is int and 1 <= rating <= 5 else None
        candidates[identity] = (rank, {
            "account_id": row.account_id, "nm_id": sku, "feedback_id": row.feedback_id, "published_at": published,
            "rating": rating, "counted": rating is not None and not any(
                has_exclusion_value(info.get(k)) for k in ("excludedFromRating", "excludeFromRating")),
            "product_name": _text(product.get("name")), "category": _text(product.get("category")),
        })
    sample = [item for _, item in candidates.values() if _in_period(window, _day(item["published_at"]))]
    return sample, products, saved_ids


def seller_sample_rows(db, account_ids, window, article=None):
    return _reviews(db, account_ids, window, article)[0]


def _observations(db, accounts, window, article, daily=False):
    connection = db.connection()
    if not connection.info.get("crm_fg_date"):
        def moscow_date(value):
            day = _day(value)
            return day.isoformat() if day else None
        connection.connection.driver_connection.create_function("crm_fg_date", 1, moscow_date, deterministic=True)
        connection.info["crm_fg_date"] = True
    inputs = []
    for model, current in ((SellerFeedbackHistory, False), (SellerFeedbackSnapshot, True)):
        conditions = [model.account_id.in_(accounts), model.observed_at.is_not(None), model.source == "seller_internal_fetch",
                      model.total_count >= 0, model.counted_count >= 0, model.counted_count <= model.total_count]
        if current:
            conditions.append(model.complete.is_(True))
        if article is not None:
            conditions.append(model.nm_id == article)
        if window.start and window.start != date.min:
            conditions.append(model.observed_at >= datetime.combine(window.start, time.min, MOSCOW).astimezone(timezone.utc))
        if window.end:
            conditions.append(model.observed_at <= datetime.combine(window.end, time.max, MOSCOW).astimezone(timezone.utc))
        inputs.append(select(model.account_id, model.nm_id, model.total_count, model.counted_count,
                             model.counted_stars_json, model.pages, model.observed_at, model.source, model.id,
                             literal(int(current)).label("current"), func.crm_fg_date(model.observed_at).label("day")).where(*conditions))
    rows = union_all(*inputs).subquery()
    group = [rows.c.account_id, rows.c.nm_id]
    if daily:
        group.append(rows.c.day)
    rank = func.row_number().over(partition_by=group, order_by=(
        rows.c.observed_at.desc(), rows.c.current.desc(), rows.c.id.desc())).label("rank")
    ranked = select(rows, rank).where(rows.c.day.is_not(None)).subquery()
    return select(ranked).where(ranked.c.rank == 1).order_by(
        ranked.c.observed_at.desc(), ranked.c.account_id, ranked.c.nm_id)


def _full(row):
    return {"account_id": row.account_id, "nm_id": row.nm_id, "total_count": row.total_count,
            "counted_count": row.counted_count, "counted_stars": read_counted_stars(row), "complete": True,
            "pages": row.pages, "source": row.source, "observed_at": _utc(row.observed_at).isoformat(), "date": row.day}


def daily_history(db, account_ids, window, article, limit):
    query = _observations(db, account_ids, window, article, daily=True)
    rows = db.execute(query.limit(limit + 1)).all()
    return {"items": sorted((_full(r) for r in rows[:limit]), key=lambda r: (r["date"], r["account_id"])),
            "has_more": len(rows) > limit,
            "scope": "Последний завершённый обход Seller за каждый московский день выбранного периода."}


def products(db, accounts, window, article=None, *, include_catalog=True):
    # F/G identities and SKU labels never span cabinets.
    accounts = tuple(dict.fromkeys(accounts))
    if len(accounts) > 1:
        return [row for account in accounts
                for row in products(db, [account], window, article, include_catalog=include_catalog)]
    sample, metadata, saved_ids = _reviews(db, accounts, window, article, collect_products=True, legacy_totals=not include_catalog)
    shapes = {}
    for item in sample:
        key = (item["account_id"], item["nm_id"])
        group = shapes.setdefault(key, {"total_count": 0, "counted_count": 0, "counted_stars": [0] * 5, "undated_count": 0})
        group["total_count"] += 1
        group["undated_count"] += int(item["published_at"] is None)
        if item["counted"]:
            group["counted_count"] += 1
            group["counted_stars"][item["rating"] - 1] += 1
    full = {}
    if include_catalog:
        full = {(r.account_id, r.nm_id): _full(r) for r in db.execute(_observations(db, accounts, window, article))
                if valid_article(r.nm_id)}
    keys = set(metadata) | set(full)
    cards = {}
    if include_catalog:
        # Keep a known product visible when its last full count falls outside the selected period.
        for model in (SellerFeedbackSnapshot, SellerFeedbackHistory):
            query = select(model.account_id, model.nm_id).where(model.account_id.in_(accounts))
            if article is not None:
                query = query.where(model.nm_id == article)
            keys.update((acc, sku) for acc, sku in db.execute(query.distinct()) if valid_article(sku))
        p = ProductSnapshot
        query = select(p.account_id, p.nm_id, p.card_json).where(p.account_id.in_(accounts))
        if article is not None:
            query = query.where(p.nm_id == article)
        for acc, sku, blob in db.execute(query):
            if valid_article(sku):
                keys.add((acc, sku))
                card = review_raw(blob)
                if card.get("nm_id") is None or str(card["nm_id"]) == sku:
                    cards[acc, sku] = card
    items = []
    for key in keys:
        labels, card = metadata.get(key, {}), cards.get(key, {})
        names, categories = labels.get("names", {}), labels.get("categories", {})
        items.append({"account_id": key[0], "nm_id": key[1],
                      "product_name": product_fields({}, card)["product_name"] or (next(iter(names.values())) if len(names) == 1 else None),
                      "category": _text(card.get("subject")) or (next(iter(categories.values())) if len(categories) == 1 else None),
                      "sample": shapes.get(key), "full": full.get(key)})
        if not include_catalog:
            items[-1]["total_saved"] = len(saved_ids.get(key, ()))
    return items


def product_page(db, accounts, window, *, category, category_unknown, article, article_unknown, q, page, page_size):
    article, category, q = article.strip(), _fold(category), _fold(q)
    if (article and article_unknown) or (category and category_unknown):
        raise HTTPException(422, "Выберите значение или отсутствие значения")
    items = [] if article_unknown or (article and not valid_article(article)) else products(db, accounts, window, article or None)
    if q:
        items = [r for r in items if q in _fold(r["product_name"]) or q in r["nm_id"]]
    categories = {}
    for label in sorted({r["category"] for r in items}, key=lambda v: (v is None, _fold(v), v or "")):
        categories.setdefault(_fold(label), label)
    if category or category_unknown:
        items = [r for r in items if (r["category"] is None if category_unknown else _fold(r["category"]) == category)]
    attach_metrics(db, items, window)
    items.sort(key=lambda r: (not r["metrics"], r["full"] is None, -(r["full"] or r["sample"] or {}).get("total_count", 0),
                              r["account_id"], r["nm_id"]))
    covered = [r["full"] for r in items if r["full"] is not None]
    totals = {"products": len(items), "covered_products": len(covered),
              "total_count": sum(r["total_count"] for r in covered) if covered else None,
              "counted_count": sum(r["counted_count"] for r in covered) if covered else None}
    offset = (page - 1) * page_size
    return {"date_from": window.start, "date_to": window.end, "scope": SCOPE, "items": items[offset:offset + page_size],
            "total": len(items), "page": page, "page_size": page_size, "has_more": offset + page_size < len(items),
            "category_options": list(categories.values()), "totals": totals}
