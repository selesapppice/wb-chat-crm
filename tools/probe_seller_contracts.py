"""Read loaded Seller chat JavaScript contracts; no runtime credentials or customer data output."""
import asyncio
import json
import re
from urllib.parse import urlsplit

from playwright.async_api import async_playwright
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from adspower_bridge import AdsPowerLocal, _connect, _supplier_id, cabinets
from app.account_registry import expected_supplier_id
from app.config import get_settings


async def main():
    settings = get_settings()
    if set(settings.active_account_ids) != {"zhelezoglo"} or settings.can_send_messages:
        raise ValueError("readonly_pilot_required")
    engine = create_engine("sqlite:///file:D:/WB_CRM/Data/crm_chats.db?mode=ro&uri=true")
    with Session(engine) as db:
        expected = expected_supplier_id(db, "zhelezoglo")
    engine.dispose()
    if not expected:
        raise ValueError("binding_required")
    ads = AdsPowerLocal(settings.adspower_api_url, settings.adspower_api_key,
                        headless=settings.adspower_start_headless)
    endpoint = await ads.endpoint(cabinets("zhelezoglo")[0].profile_id)
    if not endpoint:
        print("profile_inactive")
        return
    async with async_playwright() as pw:
        browser = await _connect(pw, endpoint)
        page = None
        try:
            if len(browser.contexts) != 1:
                raise ValueError("ambiguous_browser_context")
            context = browser.contexts[0]
            page = await context.new_page()
            scripts = []
            def observed(response):
                url = urlsplit(response.url)
                host = url.hostname or ""
                if response.request.resource_type == "script" and any(host == domain or host.endswith("." + domain) for domain in ("wildberries.ru", "wbbasket.ru")):
                    scripts.append(response)
            page.on("response", observed)
            await page.goto("https://seller.wildberries.ru/", wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(8000)
            if (await _supplier_id(context, page)).strip().lower() != expected.strip().lower():
                raise ValueError("cabinet_mismatch")
            await page.get_by_text("Ответить покупателям в чате", exact=True).click(timeout=10000)
            await page.wait_for_timeout(6000)
            if (await _supplier_id(context, page)).strip().lower() != expected.strip().lower():
                raise ValueError("cabinet_mismatch")
            results = []
            for response in scripts[:100]:
                url = urlsplit(response.url)
                item = {"asset_host": url.hostname, "asset_path": url.path, "status": response.status}
                if response.ok:
                    try:
                        body = await asyncio.wait_for(response.body(), timeout=5)
                    except Exception:
                        continue
                    if len(body) <= 8_000_000:
                        source = body.decode("utf-8", errors="replace")
                        # Only static JavaScript, never request headers / live JSON bodies.
                        snippets = []
                        for term in ("ENDPOINT_SELLER", "OLD_BASKET_DOMAIN", "NEW_BASKET_DOMAIN", "orders/positions", "seller/chat/history", "seller/download", "purchasedAt", "imageUUID"):
                            hits = list(re.finditer(re.escape(term), source))[:3]
                            snippets.extend({"term": term, "code": source[max(0,m.start()-250):m.end()+350]} for m in hits)
                        item["contracts"] = snippets
                        item["bytes"] = len(body)
                if item.get("contracts"):
                    results.append(item)
            print(json.dumps({"sid_verified": True, "scripts_observed": len(scripts), "assets": results}, ensure_ascii=False))
        finally:
            if page:
                await page.close()
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
