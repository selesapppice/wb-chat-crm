"""Read review navigation labels and paths in the open Железогло seller tab."""

import asyncio
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

from adspower_bridge import AdsPowerLocal, _connect, cabinets
from app.config import get_settings


async def main() -> None:
    settings = get_settings()
    cabinet = cabinets("zhelezoglo")[0]
    ads = AdsPowerLocal(settings.adspower_api_url, settings.adspower_api_key,
                        headless=settings.adspower_start_headless)
    endpoint = await ads.endpoint(cabinet.profile_id)
    if not endpoint:
        print("zhelezoglo_inactive")
        return
    async with async_playwright() as playwright:
        browser = await _connect(playwright, endpoint)
        try:
            for context in browser.contexts:
                for page in context.pages:
                    parsed = urlsplit(page.url)
                    if parsed.hostname != "seller.wildberries.ru":
                        continue
                    entries = await page.locator("a[href]").evaluate_all("""els => els.map(el => ({
                      text: (el.textContent || '').trim().slice(0, 100),
                      href: el.href,
                      visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                    }))""")
                    matches = []
                    for entry in entries:
                        destination = urlsplit(entry["href"])
                        label = entry["text"]
                        if "отзыв" in label.casefold() or "review" in destination.path.casefold() or "feedback" in destination.path.casefold():
                            matches.append((label, destination.hostname, destination.path, entry["visible"]))
                    print("page", parsed.path, "links", matches[:30])
                    controls = await page.locator("button,[role=button]").evaluate_all("""els => els.map(el => ({
                      text: (el.textContent || el.getAttribute('aria-label') || '').trim().slice(0, 100),
                      visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                    }))""")
                    print("controls", [(item["text"], item["visible"]) for item in controls
                                       if "отзыв" in item["text"].casefold() or "вопрос" in item["text"].casefold()][:30])
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
