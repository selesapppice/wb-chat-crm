"""Read-only, SID-checked product reporting for explicitly paired seller profiles."""

import asyncio
import logging
from datetime import datetime, timezone, timedelta
from pathlib import Path
import sys
import re

import httpx
from sqlalchemy import select, func
from .account_registry import current_browser_profile, official_supplier_id, is_enabled_account
from .models import (Account, CabinetRegistration, CabinetWritePermission, InternalWbAccountBinding,
                     ReviewSnapshot, SellerFeedbackSnapshot, ProductSnapshot)
from . import product_result_api as api
from .product_result_store import save_metrics
from .wb_rate_limits import acquire_wb_slot, defer_wb_slot, wb_retry_seconds
from .services import official_credential
from .wb_token_identity import TokenIdentityError
from .report_periods import MOSCOW

log = logging.getLogger(__name__)


def read_only(settings):
    return not settings.demo_mode and not any((settings.allow_send_messages, settings.allow_return_actions,
        settings.allow_question_answers, settings.allow_review_answers))


def profile(db, settings, key, *, feedback_reader=False):
    """Check all independent identities. Never select by display name or array position."""
    # Only the scheduled, read-only Seller GETs may coexist with chat replies.
    chat_separate = (feedback_reader and settings.public_origin and settings.require_existing_database
                     and settings.adspower_api_url.rstrip("/") == "http://127.0.0.1:50325")
    if chat_separate:
        settings = settings.model_copy(update={"allow_send_messages": False})
    if not read_only(settings) or not re.fullmatch("wb_[0-9a-f]{32}", key):
        return None
    if not is_enabled_account(db, key, settings.active_account_ids):
        return None
    reg = db.get(CabinetRegistration, key)
    sid = db.scalar(select(InternalWbAccountBinding.supplier_id).where(InternalWbAccountBinding.account_id == key))
    try:
        official_sid = official_supplier_id(db, key)
    except TokenIdentityError:
        return None
    if (not reg or not sid or not current_browser_profile(reg, sid)
            or not reg.adspower_profile_version or key != "wb_" + sid.replace("-", "")
            or official_sid != sid):
        return None
    writes = select(CabinetWritePermission.account_id).where(
        CabinetWritePermission.account_id == key, CabinetWritePermission.enabled.is_(True))
    if chat_separate:
        writes = writes.where(CabinetWritePermission.kind != "chat")
    if db.scalar(writes):
        return None
    return (reg.adspower_profile_id, reg.adspower_profile_version, sid)


def articles(db, key, *, pending=False):
    """Most recently reviewed articles first, including numeric articles from the product catalogue."""
    r, p, f = ReviewSnapshot, ProductSnapshot, SellerFeedbackSnapshot
    ranked = db.scalars(select(r.nm_id).where(r.account_id == key, r.nm_id.is_not(None)).group_by(
        r.nm_id).order_by(func.max(r.review_created_at).desc(), r.nm_id))
    ids = dict.fromkeys(ranked)
    ids.update(dict.fromkeys(db.scalars(select(p.nm_id).where(p.account_id == key).order_by(p.nm_id))))
    if pending:
        for done in db.scalars(select(f.nm_id).where(f.account_id == key, f.complete.is_(True),
                f.source == "seller_internal_fetch", f.observed_at >= datetime.now(timezone.utc)-timedelta(days=1))):
            ids.pop(done, None)
    return [nm for nm in ids if nm and re.fullmatch("[1-9][0-9]{0,14}", nm)]


async def public_cards(client, sessions, key, ids):
    updated = 0
    for start in range(0, len(ids), api.PUBLIC_BATCH_SIZE):
        chunk = ids[start:start + api.PUBLIC_BATCH_SIZE]
        res = await client.get(api.PUBLIC_URL, params=api.public_params(chunk))
        if res.status_code != 200:
            raise ValueError(f"public_http_{res.status_code}")
        data = api.parse_public(res.json(), chunk)
        with sessions() as db:
            save_metrics(db, key, data, datetime.now(timezone.utc))
        updated += len(data)
        await asyncio.sleep(1.2)
    return updated


async def stocks(client, sessions, key, token, ids, kind):
    yesterday = (datetime.now(MOSCOW).date()-timedelta(days=1)).isoformat()
    count = 0
    for start in range(0, len(ids), api.PAGE_SIZE):
        chunk = ids[start:start + api.PAGE_SIZE]
        await acquire_wb_slot(token, "stock_report", 20.25)
        res = await client.post(api.STOCK_URL, json=api.stock_payload(chunk, yesterday, kind),
                                headers={"Authorization": token})
        if res.status_code == 429:
            defer_wb_slot(token, "stock_report", wb_retry_seconds(res.headers, 60))
        if res.status_code != 200:
            raise ValueError(f"stock_http_{res.status_code}")
        data = api.parse_stock(res.json(), chunk, kind)
        with sessions() as db:
            save_metrics(db, key, data, datetime.now(timezone.utc))
        count += len(data)
        if start + api.PAGE_SIZE < len(ids):
            await asyncio.sleep(20.5)
    return count

def summary_error(exc):
    text = str(exc)
    if re.fullmatch(r"(?:stock|public|seller)_http_[0-9]{3}|[a-z_]{4,48}", text):
        return text
    return type(exc).__name__


async def refresh_api(sessions, settings, key):
    from .product_report_access import verified_for_reports
    from .official_analytics import sync_item_rating
    status = {}
    with sessions() as db:
        if not profile(db, settings, key):
            return {}
        ids = articles(db, key)
        cred = official_credential(db, settings, key)
    if not ids:
        return {}
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=30) as client:
        try:
            status["public"] = await public_cards(client, sessions, key, ids)
        except Exception as exc:
            status["public"] = summary_error(exc)
        try:
            if not cred.token or not await verified_for_reports(cred.token, key, settings):
                return {**status, "identity": "unverified"}
            with sessions() as db:
                if not profile(db, settings, key) or official_credential(db, settings, key).token != cred.token:
                    return {**status, "identity": "changed"}
                rating = await sync_item_rating(db, settings, key, cred.token)
                status["rating"] = rating.get("items", "recent" if rating.get("skipped") else "unavailable")
        except Exception as exc:
            return {**status, "analytics": summary_error(exc)}
        for kind in ("wb", "mp"):
            if kind == "mp":
                await asyncio.sleep(20.5)
            try:
                with sessions() as db:
                    if not profile(db, settings, key) or official_credential(db, settings, key).token != cred.token:
                        return {**status, "identity": "changed"}
                status[kind] = await stocks(client, sessions, key, cred.token, ids, kind)
            except Exception as exc:
                status[kind] = summary_error(exc)
                if status[kind] in {"stock_http_429", "stock_http_403", "stock_http_401"}:
                    break
    return status

async def refresh_seller(key, limit):
    # The server provides the pinned Playwright runtime separately from the web app.
    runtime = Path("/opt/wb-crm-test-playwright-1.55.0")
    if runtime.is_dir() and str(runtime) not in sys.path:
        sys.path.append(str(runtime))
    from tools.sync_seller_feedback_fg import main as seller
    return await seller(scheduled=True, registered_id=key, limit=limit)


def paired_accounts(sessions, settings, *, feedback_reader=False):
    with sessions() as db:
        keys = db.scalars(select(Account.id).join(CabinetRegistration, CabinetRegistration.account_id == Account.id)
                          .where(Account.enabled.is_(True)).order_by(Account.name)).all()
        return [key for key in keys if profile(db, settings, key, feedback_reader=feedback_reader)]


async def _cycle(sessions, settings, *, seller):
    import time
    due, started = {}, set()
    name = "Seller" if seller else "Product API"
    while read_only(settings):
        try:
            for key in paired_accounts(sessions, settings, feedback_reader=seller):
                if time.monotonic() < due.get(key, 0):
                    continue
                try:
                    if seller:
                        result = await asyncio.wait_for(refresh_seller(key, 36 if key in started else 6), 1200)
                        delay = 5 if result else 3600
                    else:
                        result = await asyncio.wait_for(refresh_api(sessions, settings, key), 360)
                        delay = 7200
                    log.info("%s %s result=%s", name, key[-6:], result)
                    started.add(key)
                    due[key] = time.monotonic() + delay
                except Exception as exc:
                    log.warning("%s %s %s", name, key[-6:], summary_error(exc))
                    due[key] = time.monotonic() + 3600
        except Exception as exc:
            log.warning("Product reporting %s", summary_error(exc))
        await asyncio.sleep(30)


def cover_batches(sessions, account):
    from .models import ReturnSnapshot
    from .return_workspace import claim_covers
    from .review_catalog import product_cards, product_cover

    from .question_repository import QuestionSnapshot

    # Load one reference per product, without reading customer text. The cache key
    # is shared between questions, reviews and returns of this seller only.
    for source, model, date in (("review", ReviewSnapshot, ReviewSnapshot.review_created_at),
                                ("question", QuestionSnapshot, QuestionSnapshot.question_created_at)):
        with sessions() as db:
            rows = db.execute(select(model.account_id, model.nm_id, func.max(model.id).label("id"))
                              .where(model.account_id == account, model.nm_id.is_not(None))
                              .group_by(model.account_id, model.nm_id)
                              .order_by(func.max(date).desc())).all()
        for start in range(0, len(rows), 100):
            batch = rows[start:start+100]
            with sessions() as db:
                cards = product_cards(db, ((account, r.nm_id) for r in batch))
            yield [(source, r.id, cover[0]) for r in batch
                   if (cover := product_cover(r, r.nm_id, cards.get((account, r.nm_id), {})))]

    last_id = None
    while True:
        with sessions() as db:
            query = select(ReturnSnapshot).where(ReturnSnapshot.account_id == account)
            if last_id is not None:
                query = query.where(ReturnSnapshot.id < last_id)
            claims = db.scalars(query.order_by(ReturnSnapshot.id.desc()).limit(100)).all()
            if not claims:
                return
            last_id = claims[-1].id
            covers = [("return", row_id, key) for row_id, key, _ in claim_covers(db, claims)]
        yield covers


async def refresh_covers(sessions, settings, delivery):
    """Warm the CRM's own cache, independently of any viewer request."""
    from fastapi import HTTPException

    while read_only(settings) and delivery and delivery.cache and delivery.cache.max_bytes and delivery.cache.ttl_seconds:
        try:
            for account in paired_accounts(sessions, settings):
                seen = set()
                for covers in cover_batches(sessions, account):
                    for source, row_id, key in covers:
                        if key in seen:
                            continue
                        seen.add(key)
                        if await asyncio.to_thread(delivery.cache.get, key, read_only=True):
                            continue
                        try:
                            with sessions() as db:
                                if not profile(db, settings, account):
                                    break
                                response = await delivery.serve(db, settings, account, source, row_id, key)
                                if response.headers.get("X-CRM-Media") == "bypass":
                                    raise RuntimeError("cover_cache_full")
                        except HTTPException as error:
                            if error.status_code == 429:
                                raise
                        await asyncio.sleep(.6)
                    await asyncio.sleep(0)
        except Exception as exc:
            log.warning("Product cover sync %s", type(exc).__name__)
        await asyncio.sleep(3600)


async def reconcile_chat_statuses(sessions, settings):
    from .seller_review_links import fill_chat_statuses
    try:
        accounts = paired_accounts(sessions, settings, feedback_reader=True)
    except Exception as exc:
        log.warning("Chat review accounts %s", type(exc).__name__)
        return
    for key in accounts:
        try:
            with sessions() as db:
                expected = profile(db, settings, key, feedback_reader=True)
            if expected:
                await fill_chat_statuses(sessions, settings, (key, expected))
        except Exception as exc:
            log.warning("Chat review status sync %s", type(exc).__name__)
        await asyncio.sleep(0)


async def refresh_loop(sessions, settings, delivery=None):
    """One reader per source. Only attach to active AdsPower profiles, never start or stop one."""
    await asyncio.sleep(12)
    await asyncio.gather(_cycle(sessions, settings, seller=True), _cycle(sessions, settings, seller=False),
                         refresh_covers(sessions, settings, delivery), reconcile_chat_statuses(sessions, settings))
