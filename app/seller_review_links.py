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


def _agrees(sample, fid, article, rid):
    """Reject inconsistent aliases, including malformed values, before writing a RID."""
    for key in ("id", "feedbackId", "feedbackID", "feedback_id"):
        if sample.get(key) not in (None, "", fid):
            return False
    for source in (sample, _obj(sample.get("feedbackInfo"))):
        if any(source.get(key) not in (None, "", rid) for key in ("rid", "rId", "srid", "srID")):
            return False
    for source in (sample, _obj(sample.get("productInfo")), _obj(sample.get("productDetails"))):
        for key in ("nmId", "nmID", "nm_id", "wbArticle", "rid_nm_id"):
            value = source.get(key)
            if value not in (None, "") and (type(value) not in (str, int) or str(value) != article):
                return False
    return True


def collect_article_links(payload, article, claims):
    """Read the very same v2 page as F/G. None permanently disqualifies a disputed ID."""
    entries, _ = _feedbacks(payload)
    stamp = datetime.now(timezone.utc).isoformat()
    for item in entries:
        fid = item.get("id")
        if not _identifier(fid):
            continue
        rid = _obj(item.get("feedbackInfo")).get("rid")
        product = _obj(item.get("productInfo"))
        if (str(product.get("wbArticle") or "") != article or not _identifier(rid)
                or not _agrees(item, fid, article, rid)):
            claims[fid] = None
            continue
        prior = claims.setdefault(fid, (article, rid, stamp))
        if prior and prior[:2] != (article, rid):
            claims[fid] = None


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
    return _attach_links(db, ACCOUNT, supplier_id, links)


def _attach_links(db, account_id, supplier_id, links, *, missing_only=False):
    """Caller owns a short local transaction. Keep original review and observation times."""
    account = db.get(Account, account_id)
    if not supplier_id or not account or not account.enabled or not db.scalar(
        select(InternalWbAccountBinding.id).where(InternalWbAccountBinding.account_id == account_id,
                                                 InternalWbAccountBinding.supplier_id == supplier_id)
    ):
        raise ValueError("supplier_not_paired")
    stats = Counter()
    rows = select(ReviewSnapshot).where(
        ReviewSnapshot.account_id == account_id, ReviewSnapshot.feedback_id.in_(list(links)))
    if missing_only:
        # Repeated F/G runs should not load the JSON of already linked reviews.
        rows = rows.where(ReviewSnapshot.rid.is_(None) | (ReviewSnapshot.rid == ""))
    for row in db.scalars(rows):
        article, rid, stamp = links[row.feedback_id]
        if (not _identifier(row.feedback_id) or not _identifier(rid)
                or not re.fullmatch(r"[1-9][0-9]{0,18}", article) or row.nm_id != article):
            stats["article_or_id_mismatch"] += 1
            continue
        try:
            raw = json.loads(row.raw_json or "{}")
        except (ValueError, TypeError):
            raw = None
        if not isinstance(raw, dict) or (F12_KEY in raw and _obj(raw[F12_KEY]).get("source") != "seller_internal_fetch"):
            stats["invalid_snapshot"] += 1
            continue
        old = f12_projection(raw, legacy_observed_at=row.last_seen_at) or {}
        info = _obj(old.get("feedbackInfo"))
        product = _obj(old.get("productInfo"))
        if (row.rid not in (None, "", rid)
                or any(not _agrees(sample, row.feedback_id, article, rid) for sample in (raw, old))
                or any(key in old and not isinstance(old[key], dict) for key in ("productInfo", "feedbackInfo"))):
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
    stats["already_linked_or_absent" if missing_only else "missing_in_crm"] = len(links) - sum(stats.values())
    return stats


async def fill_chat_statuses(sessions, settings, registered, rids=None):
    """Fill empty chat badges from confirmed order links, including orders imported later."""
    from .account_registry import reserve_registry_write
    from .case_services import _update_linked_chat_status
    from .models import Chat, OrderSnapshot
    from .product_result_sync import profile

    key, expected = registered
    missing = select(OrderSnapshot.rid).join(Chat, Chat.id == OrderSnapshot.chat_id).where(
        OrderSnapshot.account_id == key, Chat.account_id == key, Chat.is_demo.is_(False),
        Chat.review_status.is_(None), OrderSnapshot.rid != "")
    reviews = select(ReviewSnapshot).where(
        ReviewSnapshot.account_id == key, ReviewSnapshot.rid.in_(missing),
        ReviewSnapshot.status_explicit.is_(True), ReviewSnapshot.status.is_not(None))
    with sessions() as db:
        pending = set(db.scalars(reviews.with_only_columns(ReviewSnapshot.rid)))
    if rids is not None:
        pending.intersection_update(rids)
    rids = sorted(pending)
    changed = 0
    for start in range(0, len(rids), 100):
        with sessions() as db:
            reserve_registry_write(db)
            if not expected or profile(db, settings, key, feedback_reader=True) != expected:
                raise ValueError("seller_profile_changed")
            for row in db.scalars(reviews.where(ReviewSnapshot.rid.in_(rids[start:start + 100]))):
                changed += _update_linked_chat_status(db, row)
            db.commit()
        await asyncio.sleep(0)
    return changed


async def save_registered_links(sessions, settings, registered, claims):
    """After both F/G lists complete, recheck the original browser binding under each write lock."""
    from .account_registry import reserve_registry_write
    from .product_result_sync import profile

    account_id, expected = registered
    keys = [fid for fid, claim in claims.items() if claim]
    totals = Counter(conflicts_or_invalid=len(claims) - len(keys))
    for start in range(0, len(keys), 400):
        batch = {fid: claims[fid] for fid in keys[start:start + 400]}
        with sessions() as db:
            reserve_registry_write(db)
            if not expected or profile(db, settings, account_id, feedback_reader=True) != expected:
                raise ValueError("seller_profile_changed")
            totals.update(_attach_links(db, account_id, expected[2], batch, missing_only=True))
            db.commit()
        await asyncio.sleep(0)
    if totals["added"]:
        totals["chat_statuses"] = await fill_chat_statuses(
            sessions, settings, registered, (claims[fid][1] for fid in keys))
    return totals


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
