"""Check real saved F12 media links in the local CRM without opening media hosts."""

import asyncio

from playwright.async_api import async_playwright


async def count_links(page, section: str) -> int:
    url = f"http://127.0.0.1:8812/workspace?section={section}&account_id=darashina"
    if section == "returns":
        async with page.expect_response(lambda response: "/api/workspace/returns?" in response.url) as received:
            await page.goto(url, wait_until="domcontentloaded")
        payload = await (await received.value).json()
        number = next(item["request_number"] for item in payload["items"] if item.get("photos") or item.get("videos"))
        await page.locator("[data-open-return]").first.wait_for()
        assert await page.locator(".return-media").count() == 0
        await page.locator("[data-open-return]").evaluate_all(
            "(links, id) => links.find(link => link.dataset.openReturn === id).click()", number,
        )
        links = page.locator(".return-media a[href^='https://']")
        await links.first.wait_for()
        return await links.count()
    if section == "reviews":
        async with page.expect_response(lambda response: "/api/workspace/reviews?" in response.url) as received:
            await page.goto(url, wait_until="domcontentloaded")
        payload = await (await received.value).json()
        feedback_id = next(item["feedback_id"] for item in payload["items"]
                           if item.get("media", {}).get("photos") or item.get("media", {}).get("video"))
        await page.locator("[data-open-review]").first.wait_for()
        assert await page.locator(".review-copy a[href^='https://']").count() == 0
        await page.get_by_role("link", name="Открыть отзыв").evaluate_all(
            "(links, id) => links.find(link => link.dataset.openReview === id).click()", feedback_id,
        )
    else:
        await page.goto(url, wait_until="domcontentloaded")
    await page.locator(".card").first.wait_for(timeout=15_000)
    await page.get_by_text("Вложение 1").first.wait_for(timeout=15_000)
    links = page.locator(".review-copy a[href^='https://']")
    return await links.count()


async def main() -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.route("https://**/*", lambda route: route.abort())
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            returns = await count_links(page, "returns")
            reviews = await count_links(page, "reviews")
            assert returns > 0 and reviews > 0
            assert await page.evaluate("safeMediaUrl('//claim-basket.example/media')") == "https://claim-basket.example/media"
            assert await page.evaluate("safeMediaUrl({fullSizeUrl: 'https://basket.example/photo'})") == "https://basket.example/photo"
            assert await page.evaluate("safeMediaUrl('javascript:alert(1)')") == ""
            assert await page.evaluate("safeMediaUrl('http://basket.example/photo')") == ""
            assert not errors, errors
            print({"return_media_links": returns, "review_media_links": reviews, "js_errors": errors})
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
