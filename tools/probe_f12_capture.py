"""Open two read-only WB pages in temporary AdsPower tabs to verify capture."""

import asyncio
from collections import Counter
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

from adspower_bridge import AdsPowerLocal, _connect, cabinets
from app.config import get_settings


READ_ONLY_PATHS = {
    "zhelezoglo": "/suppliers-product-verification/customer-claims/under-consideration",
    "darashina": "/feedbacks/feedbacks-tab/not-answered",
}


async def main() -> None:
    settings = get_settings()
    ads = AdsPowerLocal(settings.adspower_api_url, settings.adspower_api_key, headless=settings.adspower_start_headless)
    async with async_playwright() as playwright:
        for cabinet in cabinets("all"):
            path = READ_ONLY_PATHS.get(cabinet.account_id)
            if not path:
                continue
            endpoint = await ads.endpoint(cabinet.profile_id)
            if not endpoint:
                print(cabinet.account_id, "inactive")
                continue
            browser = await _connect(playwright, endpoint)
            try:
                if len(browser.contexts) != 1:
                    print(cabinet.account_id, "ambiguous_context")
                    continue
                page = await browser.contexts[0].new_page()
                try:
                    responses: Counter[tuple[str | None, str]] = Counter()
                    def seen(response, responses=responses) -> None:
                        parsed = urlsplit(response.url)
                        if parsed.hostname and "wildberries.ru" in parsed.hostname and "/api/" in parsed.path:
                            responses[(parsed.hostname, parsed.path)] += 1
                    page.on("response", seen)
                    response = await page.goto("https://seller.wildberries.ru" + path, wait_until="domcontentloaded", timeout=60_000)
                    await page.wait_for_timeout(12_000)
                    print(cabinet.account_id, "page_status", response.status if response else None)
                    print(cabinet.account_id, "api_paths", responses.most_common(15))
                finally:
                    await page.close()
            finally:
                await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
