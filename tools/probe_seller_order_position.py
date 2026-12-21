"""Read three known purchases through the observed Seller order-info contract."""
import asyncio
import argparse
import json
import re
from urllib.parse import quote, urlsplit

from playwright.async_api import async_playwright
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import Session

from adspower_bridge import AdsPowerLocal, _connect, _supplier_id, cabinets
from app.account_registry import expected_supplier_id
from app.config import get_settings
from app.models import OrderSnapshot, Chat, Message, SalesReportOperation, ReviewSnapshot


def compare_saved_review(review, rid):
    """Only output equality flags; never print identifiers or buyer content."""
    details = review.get("feedbackInfo")
    if not isinstance(details, dict) or details.get("rid") != rid:
        return {"rid_matches": False}
    engine = create_engine("sqlite:///file:D:/WB_CRM/Data/crm_chats.db?mode=ro&uri=true")
    try:
        with Session(engine) as db:
            parent = db.scalar(select(ReviewSnapshot).where(
                ReviewSnapshot.account_id == "zhelezoglo", ReviewSnapshot.feedback_id == review.get("id")))
            child_id = review.get("childFeedbackId")
            child = db.scalar(select(ReviewSnapshot).where(
                ReviewSnapshot.account_id == "zhelezoglo", ReviewSnapshot.feedback_id == child_id)) if child_id else None
            result = {"rid_matches": True, "parent_saved": parent is not None, "child_saved": child is not None}
            if parent:
                from app.review_details import review_details
                rendered = review_details(db, [parent])[parent.id]
                result.update(parent_rid_matches=parent.rid == rid,
                    text_matches=(parent.current_text or "") == (details.get("feedbackText") or ""),
                    pros_matches=(parent.current_pros or "") == (details.get("feedbackTextPros") or ""),
                    cons_matches=(parent.current_cons or "") == (details.get("feedbackTextCons") or ""),
                    rating_matches=parent.rating == review.get("valuation"),
                    linked_original_rendered=rendered["first_version"].get("kind") == "wb_original",
                    linked_child_rendered=bool(child_id) and rendered["current_version"].get("source_feedback_id") == child_id)
            return result
    finally:
        engine.dispose()


async def probe_child(review, settings):
    from app.services import account_token
    from app.wb_case_client import WBCaseClient
    child_id = review.get("childFeedbackId")
    if not isinstance(child_id, str) or not child_id:
        return {"requested": False}
    token = account_token(settings, "zhelezoglo")
    if not token:
        return {"requested": False, "token_present": False}
    from app.communication_quota import list_wait
    quota_engine = create_engine("sqlite:///file:D:/WB_CRM/Data/crm_chats.db?mode=ro&uri=true")
    try:
        with Session(quota_engine) as db:
            if list_wait(db, "zhelezoglo", "feedback_links", token):
                return {"requested": False, "shared_pause": True}
    finally:
        quota_engine.dispose()
    # Diagnostic reads must not spend an unreserved basic-token slot.
    from app.wb_case_client import basic_wb_token
    if basic_wb_token(token):
        return {"requested": False, "use_scheduled_loader": True}
    try:
        async with WBCaseClient(token, settings.wb_feedbacks_api_base_url,
                                settings.wb_marketplace_api_base_url) as client:
            payload = await client.get_feedback(child_id, retry=False)
        data = payload.get("data") if isinstance(payload, dict) else None
        item = data.get("feedback", data) if isinstance(data, dict) else None
        result = {"requested": True, "business_error": payload.get("error") is True,
                  "data_keys": sorted(data) if isinstance(data, dict) else []}
        if isinstance(item, dict):
            result.update(id_matches=item.get("id") == child_id,
                parent_matches=item.get("parentFeedbackId") == review.get("id"),
                text_present=bool(item.get("text")), rating_present=item.get("productValuation") is not None,
                date_present=bool(item.get("createdDate")), keys=sorted(item))
        return result
    except Exception as exc:
        return {"requested": True, "error_type": type(exc).__name__}


async def main(*, known_date=False, feedback=False, child=False):
    settings = get_settings()
    if set(settings.active_account_ids) != {"zhelezoglo"} or settings.can_send_messages:
        raise ValueError("readonly_pilot_required")
    engine = create_engine("sqlite:///file:D:/WB_CRM/Data/crm_chats.db?mode=ro&uri=true")
    with Session(engine) as db:
        expected = expected_supplier_id(db, "zhelezoglo")
        latest = select(func.max(Message.occurred_at)).where(
            Message.chat_id == Chat.id, Message.account_id == Chat.account_id).scalar_subquery()
        has_sale = select(SalesReportOperation.rid).where(
            SalesReportOperation.account_id == OrderSnapshot.account_id,
            SalesReportOperation.rid == OrderSnapshot.rid,
            SalesReportOperation.nm_id == OrderSnapshot.nm_id,
            SalesReportOperation.order_date.is_not(None)).exists()
        rows = list(db.execute(select(OrderSnapshot.rid, Chat.wb_chat_id).join(
            Chat, (Chat.id == OrderSnapshot.chat_id) & (Chat.account_id == OrderSnapshot.account_id)
        ).where(OrderSnapshot.account_id == "zhelezoglo", Chat.is_demo.is_(False),
            has_sale if known_date else OrderSnapshot.order_date.is_(None)
        ).order_by(latest.desc()).limit(3)))
    engine.dispose()
    if not expected or not rows:
        print("no_confirmed_candidates")
        return
    ads = AdsPowerLocal(settings.adspower_api_url, settings.adspower_api_key,
                        headless=settings.adspower_start_headless)
    endpoint = await ads.endpoint(cabinets("zhelezoglo")[0].profile_id)
    if not endpoint:
        print("profile_inactive")
        return
    async with async_playwright() as pw:
        browser = await _connect(pw, endpoint)
        page = None
        context = capture = None
        try:
            if len(browser.contexts) != 1:
                raise ValueError("ambiguous_browser_context")
            context = browser.contexts[0]
            credentials = {}
            async def capture(request):
                if urlsplit(request.url).hostname != "seller-chat.wildberries.ru":
                    return
                try:
                    headers = await request.all_headers()
                except Exception:
                    return
                for key in ("authorizev3", "root-version", "user-agent"):
                    if headers.get(key):
                        credentials[key] = headers[key]
            context.on("request", capture)
            page = await context.new_page()
            await page.goto("https://seller.wildberries.ru/", wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(8000)
            async def verify():
                if (await _supplier_id(context, page)).strip().lower() != expected.strip().lower():
                    raise ValueError("cabinet_mismatch")
            await verify()
            if not credentials.get("authorizev3"):
                print("session_header_missing")
                return
            headers = {**credentials, "origin": "https://seller.wildberries.ru", "referer": "https://seller.wildberries.ru/"}
            if feedback:
                from tools.sync_seller_feedback_fg import TOKEN_URL
                response = await context.request.post(TOKEN_URL, headers={**headers, "content-type":"application/json"},
                    data={"params":{}, "jsonrpc":"2.0", "id":"crm-read-feedback"}, max_redirects=0, timeout=30000)
                await verify()
                token_data = await response.json() if response.ok else {}
                token = next((value for value in (
                    (token_data.get("result") or {}).get("token"),
                    (token_data.get("data") or {}).get("token"), token_data.get("token"),
                    ((token_data.get("result") or {}).get("data") or {}).get("token"),
                ) if isinstance(value,str) and value), None)
                if not token:
                    print(json.dumps({"seller_token_present":False,"http":response.status}))
                    return
                headers["wb-seller-lk"] = token
            for index, (rid, chat_id) in enumerate(rows):
                if feedback:
                    await verify()
                    response = await context.request.get(
                        "https://seller-reviews.wildberries.ru/ns/fa-seller-api/reviews-ext-seller-portal/api/v1/feedbacks/chats/" + quote(rid, safe=""),
                        headers=headers, max_redirects=0, timeout=30000)
                    await verify()
                    info = {"candidate": index, "http": response.status, "sid_verified": True}
                    if response.ok:
                        body = await response.json()
                        info["keys"] = sorted(body) if isinstance(body, dict) else []
                        info["business_error"] = body.get("error") is True if isinstance(body,dict) else True
                        if info["business_error"]:
                            reason = str(body.get("errorText") or "")
                            reason = re.sub(r"https?://\S+|[A-Za-z0-9_./+=:-]{32,}", "[redacted]", reason)
                            info["error_reason"] = reason[:240]
                        value = body.get("data") if isinstance(body, dict) else None
                        if isinstance(value, dict):
                            info["data_keys"] = sorted(value)
                            info["flags"] = {key:value.get(key) for key in (
                                "canRequestChildFeedback", "hasChildFeedback", "hasSubscription") if type(value.get(key)) is bool}
                            review = value.get("feedback")
                            info["review_present"] = isinstance(review, dict)
                            if isinstance(review, dict):
                                info["review_keys"] = sorted(review)
                                details = review.get("feedbackInfo")
                                info["detail_keys"] = sorted(details) if isinstance(details, dict) else []
                                info["crm_comparison"] = compare_saved_review(review, rid)
                                if child:
                                    info["official_child"] = await probe_child(review, settings)
                    print(json.dumps(info, ensure_ascii=False))
                    # A missing review belongs to this purchase only; it must
                    # not prevent checking the remaining bounded candidates.
                    missing_review = info.get("business_error") and info.get("error_reason") == "not-found"
                    if response.status in (401,403,429) or (info.get("business_error") and not missing_review):
                        break
                    await asyncio.sleep(2)
                    continue
                from app.seller_chat_media import shard_chat_id
                internal_id = shard_chat_id(chat_id)
                await verify()
                chat_response = await context.request.get(
                    "https://seller-chat.wildberries.ru/ns/sellers-chat-srv-1/chat/v1/seller/chat/" + internal_id,
                    headers=headers, max_redirects=0, timeout=30000)
                await verify()
                chat_info = {"candidate": index, "chat_http": chat_response.status}
                if chat_response.ok:
                    chat_data = await chat_response.json()
                    if isinstance(chat_data, dict):
                        good = chat_data.get("goodCard")
                        chat_info["chat_keys"] = sorted(chat_data)
                        chat_info["chat_matches"] = chat_data.get("chatID") == internal_id
                        if chat_info["chat_matches"] and isinstance(good, dict):
                            chat_info.update(good_keys=sorted(good), rid_matches=good.get("rid") == rid,
                                             positive_price=type(good.get("price")) in (int,float) and good["price"] > 0,
                                             currency_present=bool(good.get("priceCurrency")))
                            from app.case_services import _datetime
                            parsed_date = _datetime(good.get("date"))
                            chat_info["date_valid"] = bool(parsed_date and parsed_date.year >= 2000)
                            chat_info["date_type"] = type(good.get("date")).__name__
                            chat_info["status_type"] = type(good.get("statusID")).__name__
                print(json.dumps(chat_info, ensure_ascii=False))
                if chat_response.status in (401,403,429):
                    break
                await verify()
                response = await context.request.get(
                    "https://seller-chat.wildberries.ru/ns/sellers-chat-info/chat/v1/orders/positions/" + quote(rid, safe=""),
                    headers=headers, max_redirects=0, timeout=30000)
                await verify()
                info = {"candidate": index, "http": response.status, "sid_verified": True}
                if response.ok:
                    data = await response.json()
                    if isinstance(data, dict):
                        info.update(keys=sorted(data), types={k: type(v).__name__ for k,v in data.items()},
                                    rid_matches=data.get("rid") == rid,
                                    purchase_date_present=bool(data.get("purchasedAt")))
                        if data.get("rid") == rid:
                            info["status_key"] = data.get("status_key")
                    else:
                        info["shape"] = type(data).__name__
                print(json.dumps(info, ensure_ascii=False))
                if response.status in (401, 403, 429):
                    break
                await asyncio.sleep(2)
        finally:
            if context is not None and capture is not None:
                context.remove_listener("request", capture)
            if page:
                await page.close()
            await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--known-date", action="store_true", help="Use purchases with an already known date as a control")
    parser.add_argument("--feedback", action="store_true", help="Read the exact-purchase review and supplement capability instead")
    parser.add_argument("--child", action="store_true", help="Read the explicit child ID through the official API without saving")
    args = parser.parse_args()
    if args.child and not args.feedback:
        parser.error("--child requires --feedback")
    asyncio.run(main(known_date=args.known_date, feedback=args.feedback, child=args.child))
