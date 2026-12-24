"""Read-only Seller F/G for the original pilot or an explicitly verified CRM profile.

Temporary browser session credentials stay in memory and are never printed or saved.
"""

from __future__ import annotations

import asyncio
import argparse
from types import SimpleNamespace
from datetime import datetime, time, timedelta, timezone
from urllib.parse import urlencode, urlsplit

from playwright.async_api import async_playwright

from adspower_bridge import AdsPowerLocal, _connect, _normal, _supplier_id, cabinets
from app.config import get_settings
from app.database import SessionLocal
from app.models import CabinetRegistration, InternalWbAccountBinding, SellerFeedbackSnapshot
from app.seller_feedback_fg import SellerFeedbackFG
from app.seller_feedback_repository import upsert_fg_snapshot
from app.seller_feedback_scope import eligible_fg_articles
from app.seller_review_links import collect_article_links, save_registered_links
from sqlalchemy import select

SELLER_HOME = "https://seller.wildberries.ru/"
TOKEN_URL = "https://seller.wildberries.ru/ns/suppliers-auth/suppliers-portal-core/auth/token"
FEEDBACK_URL = "https://seller-reviews.wildberries.ru/ns/fa-seller-api/reviews-ext-seller-portal/api/v2/feedbacks"
MOSCOW = timezone(timedelta(hours=3))


async def verify_seller_context(context, expected_sid):
    # A running profile may have closed its Seller tab. Check the same origin
    # before opening the temporary tab, then verify the loaded page separately.
    seller = next((tab for tab in context.pages if tab.url.startswith(SELLER_HOME)), None)
    if await _supplier_id(context, seller or SimpleNamespace(url=SELLER_HOME)) != expected_sid:
        raise ValueError("seller_sid_mismatch")


def require_confirmed_scheduled_profile(db, cabinet):
    from app.account_registry import current_browser_profile
    registration = db.get(CabinetRegistration, cabinet.account_id)
    binding = db.scalar(select(InternalWbAccountBinding).where(
        InternalWbAccountBinding.account_id == cabinet.account_id))
    if (cabinet.account_id != "zhelezoglo" or not registration or not binding
            or registration.adspower_profile_id != cabinet.profile_id
            or registration.adspower_profile_version < 1
            or not current_browser_profile(registration, binding.supplier_id)):
        raise ValueError("seller_profile_not_confirmed")


async def collect_article(context, headers: dict[str, str], nm_id: str, end_ms: int, *,
                          registered=None, check_seller=None) -> bool:
    if registered is not None and check_seller is None:
        raise ValueError("seller_verification_required")
    counter = SellerFeedbackFG(nm_id)
    claims = {}
    for answered in (False, True):
        cursor = ""
        seen_cursors: set[str] = set()
        for page_index in range(1000):
            if check_seller is not None and await check_seller() is False:
                raise ValueError("seller_session_changed")
            params = {"cursor": cursor, "dateFrom": "1514754000000", "dateTo": str(end_ms),
                      "isAnswered": str(answered).lower(), "limit": "100", "searchText": nm_id,
                      "sortOrder": "dateDesc"}
            try:
                response = await context.request.get(FEEDBACK_URL + "?" + urlencode(params),
                                                     headers=headers, timeout=30_000, max_redirects=0)
            except Exception:
                print("feedback_request_failed", nm_id, answered)
                return False
            if not response.ok:
                print("feedback_error", nm_id, answered, response.status)
                return False
            try:
                payload = await response.json()
                cursor = counter.add_page(payload, answered=answered)
                if registered is not None:
                    collect_article_links(payload, nm_id, claims)
            except (ValueError, TypeError):
                print("feedback_response_invalid", nm_id, answered)
                return False
            if not cursor:
                counter.finish_state(answered=answered)
                break
            if cursor in seen_cursors:
                print("feedback_cursor_repeated", nm_id, answered)
                return False
            seen_cursors.add(cursor)
            await asyncio.sleep(1)
        else:
            print("page_cap_reached", nm_id, answered)
            return False
    result = counter.result()
    if not result.complete:
        print("incomplete", nm_id)
        return False
    if check_seller is not None and await check_seller() is False:
        raise ValueError("seller_session_changed")
    with SessionLocal() as db:
        target = "zhelezoglo"
        if registered is not None:
            from app.account_registry import reserve_registry_write
            from app.product_result_sync import profile
            reserve_registry_write(db)
            target, expected = registered
            if not expected or profile(db, get_settings(), target, feedback_reader=True) != expected:
                raise ValueError("seller_profile_changed")
        upsert_fg_snapshot(db, target, nm_id, result.total_count,
                           result.counted_count, datetime.now(timezone.utc), result.pages, True,
                           counted_stars=[result.stars[score] for score in range(1, 6)])
        db.commit()
    print("fg_saved", nm_id, result.total_count, result.counted_count, "pages", result.pages)
    if registered is not None and claims:
        # A failed local link update cannot invalidate a complete F/G observation.
        try:
            totals = await save_registered_links(SessionLocal, get_settings(), registered, claims)
        except Exception as exc:
            print("fg_review_links_failed", type(exc).__name__)
        else:
            print("fg_review_links", dict(totals))
    return True


async def main(nm_id: str = "1110344476", all_saved: bool = False, force: bool = False, review_links: bool = False, review_article: str | None = None, product_report: bool = False, product_details: bool = False, product_metrics: bool = False, return_archive: bool = False, *, scheduled: bool = False, registered_id: str | None = None, limit: int = 12) -> int | dict | None:
    if (product_report or product_details or product_metrics or return_archive) and (review_links or review_article is not None or all_saved or sum((product_report, product_details, product_metrics, return_archive)) > 1):
        raise ValueError("select_one_report")
    if review_article is not None:
        import re
        if not re.fullmatch("[1-9][0-9]{0,18}", review_article) or all_saved or review_links:
            raise ValueError("invalid_review_article")
        nm_id, review_links = review_article, True
    settings = get_settings()
    from app.finance_sales_schedule import writes_disabled
    from app.seller_product_schedule import permitted
    scheduled_read = (scheduled and not review_links and review_article is None
                      and any((product_report, product_details, product_metrics, return_archive))
                      and permitted(settings))
    if (review_links or product_report or product_details or product_metrics or return_archive) and (set(settings.active_account_ids) != {"zhelezoglo"} or (settings.can_send_messages and not scheduled_read)
                         or urlsplit(settings.adspower_api_url).hostname not in ("127.0.0.1", "localhost")
                         or not settings.database_url.startswith("sqlite:///") or all_saved):
        raise ValueError("local_read_only_pilot_required")
    registered = None
    if registered_id is not None:
        from app.product_result_sync import profile, articles as pending_articles
        if (not scheduled or any((review_links, product_report, product_details, product_metrics, return_archive, force, all_saved))
                or settings.adspower_api_url.rstrip("/") != "http://127.0.0.1:50325" or not 1 <= limit <= 100):
            raise ValueError("registered_read_only_required")
        with SessionLocal() as db:
            scope = profile(db, settings, registered_id, feedback_reader=True)
            if not scope:
                raise ValueError("unconfirmed_profile")
            selected = pending_articles(db, registered_id, pending=True)[:limit]
        if not selected:
            return 0
        registered = (registered_id, scope)
        cabinet = SimpleNamespace(account_id=registered_id, profile_id=scope[0])
    else:
        cabinet = cabinets("zhelezoglo")[0]
    if scheduled_read and not writes_disabled(settings):
        with SessionLocal() as db:
            require_confirmed_scheduled_profile(db, cabinet)
    ads = AdsPowerLocal(settings.adspower_api_url, settings.adspower_api_key,
                        headless=settings.adspower_start_headless)
    endpoint = await ads.endpoint(cabinet.profile_id)
    if not endpoint:
        print("profile_inactive")
        return
    async with async_playwright() as playwright:
        browser = await _connect(playwright, endpoint)
        try:
            if len(browser.contexts) != 1:
                raise ValueError("ambiguous_browser_context")
            context = browser.contexts[0]
            if registered:
                await verify_seller_context(context, scope[2])
            credentials: dict[str, str] = {}
            async def capture(request):
                if request.url.startswith("https://seller.wildberries.ru/"):
                    try:
                        headers = await request.all_headers()
                    except Exception:  # The temporary page may already have closed.
                        return
                    for key in ("authorizev3", "root-version", "user-agent"):
                        if headers.get(key):
                            credentials[key] = headers[key]
            page = await context.new_page()
            page.on("request", capture)
            try:
                await page.goto(SELLER_HOME, wait_until="domcontentloaded", timeout=60_000)
                await page.wait_for_timeout(8_000)
                body = _normal(await page.locator("body").inner_text())
                if not registered and _normal(cabinet.expected_entity) not in body:
                    print("entity_mismatch")
                    return
                supplier_id = await _supplier_id(context, page)
                if registered and supplier_id != scope[2]:
                    raise ValueError("seller_sid_mismatch")

                async def check_seller():
                    if not page.url.startswith(SELLER_HOME) or await _supplier_id(context, page) != supplier_id:
                        raise ValueError("seller_session_changed")
                    with SessionLocal() as verify_db:
                        if profile(verify_db, settings, registered_id, feedback_reader=True) != scope:
                            raise ValueError("seller_profile_changed")
                with SessionLocal() as db:
                    bound = db.scalar(select(InternalWbAccountBinding).where(
                        InternalWbAccountBinding.account_id == cabinet.account_id,
                        InternalWbAccountBinding.supplier_id == supplier_id,
                    ))
                    if bound is None:
                        print("supplier_not_paired")
                        return
                    articles = selected if registered else eligible_fg_articles(db, "zhelezoglo") if all_saved else [nm_id]
                    if all_saved and not force:
                        recent = datetime.now(timezone.utc) - timedelta(hours=24)
                        current = {row.nm_id for row in db.scalars(select(SellerFeedbackSnapshot).where(
                            SellerFeedbackSnapshot.account_id == "zhelezoglo",
                            SellerFeedbackSnapshot.complete.is_(True),
                        )) if row.observed_at and row.observed_at.replace(tzinfo=timezone.utc) >= recent}
                        articles = [value for value in articles if value not in current]
                    articles.sort()
                print("articles", len(articles))
                if not articles:
                    return
                if not credentials.get("authorizev3"):
                    print("session_header_missing")
                    return
                headers = {
                    "accept": "*/*", "content-type": "application/json",
                    "authorizev3": credentials["authorizev3"],
                    **({"root-version": credentials["root-version"]} if credentials.get("root-version") else {}),
                    "origin": SELLER_HOME.rstrip("/"), "referer": SELLER_HOME,
                }
                if credentials.get("user-agent"):
                    headers["user-agent"] = credentials["user-agent"]
                token_response = await context.request.post(
                    TOKEN_URL, headers=headers,
                    data={"params": {}, "jsonrpc": "2.0", "id": "crm-fg-probe"}, timeout=30_000, max_redirects=0,
                )
                if not token_response.ok:
                    print("token_status", token_response.status)
                    return
                token_data = await token_response.json()
                token = next((str(value) for value in (
                    (token_data.get("result") or {}).get("token"),
                    (token_data.get("data") or {}).get("token"), token_data.get("token"),
                    ((token_data.get("result") or {}).get("data") or {}).get("token"),
                ) if value), "")
                if not token:
                    print("seller_token_missing")
                    return
                headers["wb-seller-lk"] = token
                if product_report or product_details or product_metrics or return_archive:
                    from app.product_feedback_report import sync_product_feedback
                    from app.seller_product_sync import sync_product_details
                    from app.seller_product_metrics import sync_product_metrics
                    from app.seller_claim_archive import sync_claim_archive

                    async def verify_product_scope():
                        if await _supplier_id(context, page) != supplier_id:
                            return False
                        if scheduled_read and not writes_disabled(settings):
                            with SessionLocal() as db:
                                require_confirmed_scheduled_profile(db, cabinet)
                        return True

                    collect = sync_claim_archive if return_archive else sync_product_feedback if product_report else sync_product_metrics if product_metrics else sync_product_details
                    return await collect(context, headers, verify_product_scope, supplier_id, SessionLocal)
                if review_links:
                    from app.seller_review_links import sync_links

                    async def verify():
                        return await _supplier_id(context, page) == supplier_id

                    await sync_links(context, headers, verify, supplier_id, SessionLocal, nm_id=review_article)
                    return
                end = datetime.combine(datetime.now(MOSCOW).date(), time.max, tzinfo=MOSCOW)
                saved = 0
                for article in articles:
                    if not await collect_article(context, headers, article, int(end.timestamp() * 1000),
                                                 registered=registered, check_seller=check_seller if registered else None):
                        if registered:
                            raise RuntimeError("seller_incomplete")
                        break
                    saved += 1
                    await asyncio.sleep(1)
                if registered:
                    return saved
            finally:
                page.remove_listener("request", capture)
                await page.close()
        finally:
            # Playwright disconnects from existing AdsPower browsers on context exit.
            if not registered:
                await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--article", default="1110344476")
    parser.add_argument("--all-saved", action="store_true")
    parser.add_argument("--return-archive", action="store_true", help="Read Seller archive IDs and claim objects without taking actions")
    parser.add_argument("--force", action="store_true", help="Refresh complete results younger than 24 hours")
    parser.add_argument("--review-links", action="store_true", help="Match both Seller review lists to saved orders")
    parser.add_argument("--review-article", help="Seller v2: verify review links for one WB article in both lists")
    parser.add_argument("--product-report", action="store_true", help="Read Seller product ratings for known chat articles")
    parser.add_argument("--product-details", action="store_true", help="Read Seller catalogue and price tables for chat articles")
    parser.add_argument("--product-metrics", action="store_true", help="Read observed product funnel, daily orders and buyout-price history")
    args = parser.parse_args()
    asyncio.run(main(args.article, args.all_saved, args.force, args.review_links, args.review_article, args.product_report, args.product_details, args.product_metrics, args.return_archive))
