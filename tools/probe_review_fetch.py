"""Open review section in a temporary Железогло AdsPower tab; print paths only."""

import asyncio
import json
from collections import Counter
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
            context = browser.contexts[0]
            original = set(context.pages)
            page = await context.new_page()
            responses: Counter[tuple[str, str, int]] = Counter()
            question_shapes = []

            def observed(response) -> None:
                parsed = urlsplit(response.url)
                if (parsed.hostname or "").endswith("wildberries.ru") and "/api/" in parsed.path:
                    responses[(parsed.hostname or "", parsed.path, response.status)] += 1
                if parsed.hostname == "seller-reviews.wildberries.ru" and parsed.path.endswith("/api/v3/questions"):
                    asyncio.create_task(question_shape(response))

            async def question_shape(response) -> None:
                try:
                    payload = json.loads(await response.body())
                    data = payload.get("data") if isinstance(payload, dict) else None
                    questions = data.get("questions") if isinstance(data, dict) else None
                    first = questions[0] if isinstance(questions, list) and questions else {}
                    question_shapes.append({"top": sorted(payload), "data": sorted(data) if isinstance(data, dict) else [],
                                            "count": len(questions) if isinstance(questions, list) else None,
                                            "first": sorted(first) if isinstance(first, dict) else [],
                                            "product": sorted(first.get("productInfo", {})) if isinstance(first, dict) and isinstance(first.get("productInfo"), dict) else [],
                                            "question": sorted(first.get("questionInfo", {})) if isinstance(first, dict) and isinstance(first.get("questionInfo"), dict) else [],
                                            "statuses": sorted({str(q.get("questionInfo", {}).get("status")) for q in questions}) if isinstance(questions, list) else [],
                                            "answer_keys": sorted({key for q in questions for key in q.get("answer", {})}) if isinstance(questions, list) else []})
                except Exception as exc:
                    question_shapes.append({"error_type": type(exc).__name__})

            context.on("response", observed)
            try:
                await page.goto("https://seller.wildberries.ru/", wait_until="domcontentloaded", timeout=60_000)
                button = page.get_by_role("button", name="Ответить на отзывы")
                print("review_button_count", await button.count())
                await button.first.click(timeout=20_000)
                await page.wait_for_timeout(10_000)
                print("review_pages", [(urlsplit(tab.url).hostname, urlsplit(tab.url).path)
                                       for tab in context.pages if tab not in original])
                print("fetch_paths", responses.most_common(30))
                print("question_shapes", question_shapes)
            finally:
                context.remove_listener("response", observed)
                for tab in context.pages:
                    if tab not in original:
                        await tab.close()
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
