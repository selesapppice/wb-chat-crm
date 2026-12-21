"""Exercise saved and previous WB answers without a browser connection to WB."""
import json
import os
from urllib.parse import urlsplit

import pytest

from app import main
from app.case_services import cache_order_from_chat
from app.models import Chat, ReviewSnapshot, utcnow
from app.review_answer_evidence import EVIDENCE_KEY
from app.user_auth import AUTH_COOKIE
from test_personal_windows import employees as employees, FIRST, ORIGIN


def test_answer_states_list_detail_and_linked_chat(employees):
    pw = pytest.importorskip("playwright.sync_api")
    client, _ = employees
    previous = "Предыдущий ответ продавца"
    current = "Спасибо за ваш отзыв"
    examples = {
        "answered": ("Есть ответ продавца", {"_official_source": "wb_feedback_api", "answer": {"text": current}}, current),
        "unanswered": ("Без ответа", {EVIDENCE_KEY: {"state": "unanswered", "source": "official"}}, previous),
        "rating_only": ("Только оценка", {"_official_source": "wb_feedback_api", "productValuation": 5,
                                         "text": "", "pros": "", "cons": "", "photoLinks": [], "video": None,
                                         "bables": [], "answer": None}, None),
        "unknown": ("Статус ответа неизвестен", {}, None),
    }
    with main.auth_session_factory.begin() as db:
        chat = db.get(Chat, 1)
        chat.raw_json = json.dumps({"goodCard": {"rid": "rid-1"}})
        for key, (_, raw, text) in examples.items():
            db.add(ReviewSnapshot(account_id=FIRST, feedback_id=key, nm_id="101", rating=5,
                                  rid="rid-1" if key == "unanswered" else None,
                                  current_text=None if key == "rating_only" else "Отзыв покупателя",
                                  review_created_at=utcnow(), seller_answer_text=text, raw_json=json.dumps(raw)))
        db.flush()
        cache_order_from_chat(db, chat)

    errors = []

    def serve(route):
        req = route.request
        parts = urlsplit(req.url)
        if (parts.scheme, parts.netloc) != ("http", urlsplit(ORIGIN).netloc) or req.method not in ("GET", "HEAD"):
            errors.append((req.method, parts.hostname, parts.path))
            return route.abort()
        client.cookies.clear()
        response = client.request(req.method, parts.path + "?" + parts.query,
                                  headers=req.all_headers(), follow_redirects=False)
        if response.status_code >= 400:
            errors.append((parts.path, response.status_code))
        headers = {k: v for k, v in response.headers.items() if k not in ("content-length", "content-encoding")}
        route.fulfill(status=response.status_code, headers=headers, body=response.content)

    def check_history(root):
        history = root.locator("[data-previous-answer]")
        pw.expect(history.locator("summary")).to_contain_text("Ранее сохранённый ответ")
        pw.expect(history.locator("p")).to_be_hidden()
        history.locator("summary").click()
        pw.expect(history.locator("p")).to_be_visible()
        pw.expect(history.locator("p")).to_have_text(previous)

    with pw.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        context = browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block")
        context.set_default_timeout(6000)
        context.add_cookies([{"name": AUTH_COOKIE, "value": client.cookies.get(AUTH_COOKIE), "url": ORIGIN,
                              "httpOnly": True, "sameSite": "Strict"}])
        context.route("**/*", serve)
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            page.goto(ORIGIN + "/workspace?section=reviews&account_id=" + FIRST)
            for key, (label, _, _) in examples.items():
                card = page.locator(f'article[data-review-id="{key}"]')
                pw.expect(card.locator(f'[data-review-answer-state="{key}"]')).to_have_text(label)
            pw.expect(page.locator("#content")).not_to_contain_text(previous)
            for key in ("answered", "rating_only", "unknown", "unanswered"):
                page.locator(f'[data-open-review="{key}"]').click()
                detail = page.locator(f'.review-detail[data-review-id="{key}"]')
                pw.expect(detail.locator(f'[data-review-answer-state="{key}"]')).to_have_text(examples[key][0])
                pw.expect(detail.locator('[data-open-send="public"]')).to_be_disabled()
                if key == "answered":
                    pw.expect(detail.locator("[data-current-answer]")).to_contain_text(current)
                else:
                    pw.expect(detail.locator("[data-current-answer]")).to_have_count(0)
                if key == "unanswered":
                    check_history(detail)
                else:
                    pw.expect(detail.locator("[data-previous-answer]")).to_have_count(0)
                    page.locator("[data-review-list]").click()
            page.goto(ORIGIN + "/?account_id=" + FIRST + "&chat_id=1")
            pw.expect(page.locator("#buyerName")).to_have_text("Василиса")
            page.locator("#headerReview").click()
            drawer = page.locator("#drawerSellerAnswerCard")
            pw.expect(drawer).to_be_visible()
            pw.expect(drawer).to_have_attribute("data-review-answer-state", "unanswered")
            pw.expect(drawer.locator("#drawerSellerAnswer")).to_have_text("Без ответа")
            pw.expect(drawer.locator("#drawerSellerAnswerMeta")).to_be_empty()
            check_history(drawer)
            assert not errors
        finally:
            context.close()
            browser.close()
