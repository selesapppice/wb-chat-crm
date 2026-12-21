"""Read question navigation controls in a temporary Железогло tab."""

import asyncio
import json
import re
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
            page = await context.new_page()
            try:
                await page.goto("https://seller.wildberries.ru/",
                                wait_until="domcontentloaded", timeout=60_000)
                await page.get_by_role("button", name="Ответить на отзывы").first.click(timeout=20_000)
                await page.wait_for_timeout(3_000)
                controls = await page.locator("a,button,[role=tab],[role=button]").evaluate_all("""els => els.map(el => ({
                  text: (el.textContent || el.getAttribute('aria-label') || '').trim().replace(/\\s+/g,' ').slice(0, 80),
                  tag: el.tagName,
                  href: el.href || '',
                  visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                }))""")
                for item in controls:
                    label = item["text"]
                    if item["visible"] and any(word in label.casefold() for word in ("вопрос", "отвеч", "неотвеч", "новые", "все")):
                        destination = urlsplit(item["href"])
                        print("control", item["tag"], label, destination.hostname, destination.path)
                print("page", urlsplit(page.url).path)
                await page.get_by_role("button", name=re.compile("Вопросы")).first.click(timeout=15_000)
                await page.wait_for_timeout(3_000)
                print("questions_page", urlsplit(page.url).path)
                question_controls = await page.locator("a,button,[role=tab]").evaluate_all("""els => els.map(el => ({
                  text: (el.textContent || el.getAttribute('aria-label') || '').trim().replace(/\\s+/g,' ').slice(0, 80),
                  visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                }))""")
                print("question_controls", [item["text"] for item in question_controls if item["visible"] and
                                             any(word in item["text"].casefold() for word in ("ответ", "новые", "все"))][:25])
                shapes = []

                async def shape(response) -> None:
                    try:
                        payload = json.loads(await response.body())
                        questions = payload.get("data", {}).get("questions", [])
                        shapes.append({"count": len(questions),
                                       "statuses": sorted({str(q.get("questionInfo", {}).get("status")) for q in questions}),
                                       "first_keys": sorted(questions[0]) if questions else [],
                                       "answer_keys": sorted({key for q in questions for key in q.get("answer", {})}),
                                       "answer_statuses": sorted({str(q.get("answer", {}).get("status")) for q in questions}),
                                       "with_answer_text": sum(bool(q.get("answer", {}).get("answerText")) for q in questions),
                                       "with_answer_date": sum(bool(q.get("answer", {}).get("createdDate")) for q in questions),
                                       "question_info_keys": sorted({key for q in questions for key in q.get("questionInfo", {})})})
                    except Exception as exc:
                        shapes.append({"error_type": type(exc).__name__})

                def seen(response) -> None:
                    target = urlsplit(response.url)
                    if target.hostname == "seller-reviews.wildberries.ru" and target.path.endswith("/api/v3/questions"):
                        asyncio.create_task(shape(response))

                context.on("response", seen)
                try:
                    await page.get_by_text("Есть ответ", exact=True).click(timeout=15_000)
                    await page.wait_for_timeout(5_000)
                    print("answered_page", urlsplit(page.url).path)
                    print("answered_shapes", shapes)
                finally:
                    context.remove_listener("response", seen)
            finally:
                await page.close()
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
