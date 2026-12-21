"""Match Seller review IDs to verified order numbers. No buyer data or auth in logs."""
from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import urlencode

from sqlalchemy import select, text

from .models import Account, InternalWbAccountBinding, ReviewSnapshot
from .review_f12 import F12_KEY, f12_projection, valid_feedback_id
from .seller_feedback_fg import _feedbacks

ACCOUNT = "zhelezoglo"
URL = "https://seller-reviews.wildberries.ru/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/feedbacks"
ARTICLE_URL = "https://seller-reviews.wildberries.ru/ns/fa-seller-api/reviews-ext-seller-portal/api/v2/feedbacks"


def _obj(value):
    return value if isinstance(value, dict) else {}


def _identifier(value):
    return (valid_feedback_id(value) and value.lower() not in {"0", "null", "none", "undefined", "redacted"}
            and bool(re.fullmatch(r"[a-zA-Z0-9_.:=+/@-]+", value)))


async def collect_links(context, headers, verify, *, pause=1.2, max_pages=400, nm_id=None):
    """Require both lanes to finish. Discard ambiguous duplicates across pages."""
    if nm_id is not None and not re.fullmatch(r"[1-9][0-9]{0,18}", nm_id):
        raise ValueError("invalid_article")
    end_ms = str(int(datetime.now(timezone.utc).timestamp() * 1000))
    links, conflicts, stats = {}, set(), Counter()
    for answered in ("false", "true"):
        cursor, cursors = "", set()
        for _ in range(max_pages):
            if not await verify():
                raise ValueError("supplier_changed")
            params = dict(cursor=cursor, isAnswered=answered, limit=100, sortOrder="dateDesc")
            endpoint = URL
            if nm_id:
                endpoint = ARTICLE_URL
                params.update(searchText=nm_id, dateFrom="1514754000000", dateTo=end_ms)
            response = await context.request.get(endpoint + "?" + urlencode(params), headers=headers,
                                                 timeout=30000, max_redirects=0)
            try:
                if not response.ok:
                    raise RuntimeError(f"seller_http_{response.status}")
                rows, cursor = _feedbacks(await response.json())
            finally:
                await response.dispose()
            if not await verify():
                raise ValueError("supplier_changed")
            stamp = datetime.now(timezone.utc).isoformat()
            stats["pages"] += 1
            stats["rows"] += len(rows)
            for item in rows:
                fid = item.get("id")
                rid = _obj(item.get("feedbackInfo")).get("rid")
                product = _obj(item.get("productInfo"))
                article = str(product.get("wbArticle" if nm_id else "nmId") or "")
                if nm_id and (article != nm_id or str(product.get("nmId") or nm_id) != nm_id):
                    stats["other_article"] += 1
                    continue
                stats["answered" if answered == "true" else "unanswered"] += 1
                if not (_identifier(fid) and _identifier(rid) and re.fullmatch(r"[1-9][0-9]{0,18}", article)):
                    stats["invalid"] += 1
                    continue
                if fid in links and links[fid][:2] != (article, rid):
                    conflicts.add(fid)
                links[fid] = (article, rid, stamp)
            if stats["pages"] % 25 == 0:
                print("seller_progress", dict(stats), flush=True)
            if not cursor:
                break
            if cursor in cursors or not rows:
                raise ValueError("invalid_pagination")
            cursors.add(cursor)
            await asyncio.sleep(pause)
        else:
            raise ValueError("page_cap")
        if answered == "false":
            await asyncio.sleep(pause)
    for fid in conflicts:
        links.pop(fid)
    stats["conflicts"] = len(conflicts)
    stats["unique"] = len(links)
    return links, stats


def attach_links(db, supplier_id, links):
    """Caller owns a short local transaction. Keep original review and observation times."""
    account = db.get(Account, ACCOUNT)
    if not supplier_id or not account or not account.enabled or not db.scalar(
        select(InternalWbAccountBinding.id).where(InternalWbAccountBinding.account_id == ACCOUNT,
                                                 InternalWbAccountBinding.supplier_id == supplier_id)
    ):
        raise ValueError("supplier_not_paired")
    stats = Counter()
    for row in db.scalars(select(ReviewSnapshot).where(
            ReviewSnapshot.account_id == ACCOUNT, ReviewSnapshot.feedback_id.in_(list(links)))):
        article, rid, stamp = links[row.feedback_id]
        if not _identifier(rid) or not article.isdigit() or str(row.nm_id or "") != article:
            stats["article_or_id_mismatch"] += 1
            continue
        try:
            raw = json.loads(row.raw_json or "{}")
        except (ValueError, TypeError):
            raw = None
        if not isinstance(raw, dict) or (F12_KEY in raw and not f12_projection(raw)):
            stats["invalid_snapshot"] += 1
            continue
        old = f12_projection(raw, legacy_observed_at=row.last_seen_at) or {}
        info = _obj(old.get("feedbackInfo"))
        product = _obj(old.get("productInfo"))
        ids = [row.rid, raw.get("rid"), raw.get("rId"), raw.get("srid"), old.get("rid"), info.get("rid")]
        articles = [product.get("nmId"), product.get("wbArticle"), _obj(raw.get("productDetails")).get("nmId")]
        if (any(x not in (None, "", rid) for x in ids)
                or any(x not in (None, "") and str(x) != article for x in articles)
                or raw.get("id") not in (None, row.feedback_id)):
            stats["conflict"] += 1
            continue
        if row.rid == rid:
            stats["unchanged"] += 1
            continue
        raw[F12_KEY] = {**old, "source": "seller_internal_fetch",
                        "observed_at": old.get("observed_at") or stamp, "rid_observed_at": stamp,
                        "rid": rid, "feedbackInfo": {**info, "rid": rid},
                        "productInfo": {**product, "nmId": product.get("nmId") or article}}
        row.rid = rid
        row.raw_json = json.dumps(raw, ensure_ascii=False)
        row.updated_at = datetime.now(timezone.utc)
        stats["added"] += 1
    stats["missing_in_crm"] = len(links) - sum(stats.values())
    return stats


async def sync_links(context, headers, verify, supplier_id, sessions, *, nm_id=None):
    links, stats = await collect_links(context, headers, verify, nm_id=nm_id)
    print("seller_scan", dict(stats), flush=True)
    totals = Counter()
    keys = list(links)
    for start in range(0, len(keys), 400):
        if not await verify():
            raise ValueError("supplier_changed")
        with sessions() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            batch = {fid: links[fid] for fid in keys[start:start+400]}
            totals.update(attach_links(db, supplier_id, batch))
            db.commit()
    print("seller_review_links", dict(totals), flush=True)
