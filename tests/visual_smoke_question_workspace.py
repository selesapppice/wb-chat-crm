"""Exercise questions and local draft preparation using intercepted fixture requests."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
from workspace_browser_fixture import workspace_page


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://questions-fixture.test"
PRODUCTS = [
    {"nm_id": "11", "product_name": "Лампа", "supplier_article": "L11", "photo_url": "https://photo.invalid/11"},
    {"nm_id": "22", "product_name": "Лампа", "supplier_article": "L22", "photo_url": None},
]


def question(account, key, product, answered=False):
    return {**product, "question_id": key, "account_id": account, "is_answered": answered, "was_viewed": False,
            "text": "Вопрос " + key + " · " + account, "created_at": "2026-12-01T22:15:00",
            "answer_text": "Ответ продавца" if answered else "", "product_photo_url": product["photo_url"],
            "product_details": {"brand": "Форум", "description": "Светильник с регулировкой",
                                "characteristics": [{"name": "Мощность", "value": "24 Вт"}], "dimensions": {"height": 17}}}


ROWS = [question("a", f"q{i}", PRODUCTS[0]) for i in range(50)] + [
    question("a", "same", PRODUCTS[1]), question("a", "next", PRODUCTS[1]), question("a", "answered", PRODUCTS[1], True),
    question("b", "same", PRODUCTS[0], True)]


def run():
    unexpected, errors, calls = [], [], []
    sent = []

    def serve(route):
        parsed = urlsplit(route.request.url)
        if (parsed.hostname == "questions-fixture.test" and route.request.method == "POST"
                and parsed.path in {"/api/workspace/answers/question/a/q0", "/api/workspace/answers/question/a/q1"}):
            sent.append(route.request.post_data_json)
            return route.fulfill(json={"verified": True, "audience": sent[-1]["audience"]})
        if route.request.method != "GET":
            unexpected.append(route.request.method)
            return route.abort()
        if parsed.hostname == "photo.invalid":
            return route.fulfill(status=204)
        if parsed.hostname != "questions-fixture.test":
            unexpected.append(parsed.hostname)
            return route.abort()
        path = parsed.path
        if path == "/workspace":
            html = workspace_page(ROOT)
            return route.fulfill(content_type="text/html; charset=utf-8", body=html)
        if path.startswith("/static/"):
            return route.fulfill(path=ROOT / "app/static" / Path(path).name)
        q = {k: values[0] for k, values in parse_qs(parsed.query).items()}
        calls.append((path, q))
        if path == "/api/workspace/meta":
            data = {"accounts": [{"id": a, "name": a} for a in ("a", "b")], "sources": [], "mode": "demo",
                    "reply_actions": {"a": {"question": True}}}
        elif path == "/api/reply-templates/a" and q.get("kind") == "question":
            data = {"templates": [{"id": 1, "title": "Инструкция", "text": "В комплекте есть инструкция."}],
                    "authenticated": True, "can_manage_shared": False}
        elif path in ("/api/workspace/questions", "/api/workspace/question-products"):
            rows = [r for r in ROWS if r["account_id"] == q["account_id"]]
            for key in ("nm_id", "question_id"):
                if key in q:
                    rows = [r for r in rows if r[key] == q[key]]
            if q.get("answer_unknown") == "true":
                rows = [r for r in rows if r["is_answered"] is None]
            if "answered" in q:
                rows = [r for r in rows if str(r["is_answered"]).lower() == q["answered"]]
            if "q" in q:
                rows = [r for r in rows if q["q"] in r["product_name"] + r["text"]]
            if "article" in q:
                rows = [r for r in rows if q["article"] in (r["nm_id"], r["supplier_article"])]
            if path.endswith("question-products"):
                rows = [{**product, "account_id": q["account_id"], "question_count": count} for product in PRODUCTS
                        if (count := sum(r["nm_id"] == product["nm_id"] for r in rows))]
            page_number, size = int(q.get("page", 1)), int(q.get("page_size", 50))
            pages = max(1, (len(rows) + size - 1) // size)
            data = {"items": rows[(page_number - 1)*size:page_number*size], "total": len(rows),
                    "page": page_number, "pages": pages, "has_more": page_number < pages,
                    "has_saved_questions": True, "available": True, "message": "Нет подходящих вопросов"}
        else:
            unexpected.append(path)
            return route.abort()
        return route.fulfill(content_type="application/json", body=json.dumps(data))

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 850}, timezone_id="America/New_York")
        page.add_init_script("""{
          const schedule = window.setInterval;
          window.setInterval = (callback, delay, ...args) => {
            if (delay === 30000) window.refreshQuestionFixture = callback;
            return schedule(callback, delay, ...args);
          };
        }""")
        page.route("**/*", serve)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(ORIGIN + "/workspace?section=questions&account_id=a")
        expect(page.locator("[data-question-id]")).to_have_count(50)
        expect(page.locator("[data-question-id] time").first).to_contain_text("01:15 МСК")
        page.locator('[data-question-page="2"]').click()
        expect(page.locator("[data-question-id]")).to_have_count(3)
        page.locator("#questionStatusFilter").select_option("true")
        expect(page.locator("[data-question-id]")).to_have_count(1)
        expect(page.locator("[data-question-id=answered]")).to_contain_text("Ответ продавца")
        unknown = question("a", "unknown", PRODUCTS[1], None)
        ROWS.append(unknown)
        page.locator("#questionStatusFilter").select_option("unknown")
        expect(page.locator("[data-question-id]")).to_have_count(1)
        unconfirmed = page.locator("[data-question-id=unknown]")
        expect(unconfirmed).to_contain_text("Статус ответа не передан")
        unconfirmed.locator("[data-draft-editor] summary").click()
        expect(unconfirmed.locator("[data-draft-text]")).to_be_editable()
        expect(unconfirmed.locator("[data-open-send=public]")).to_be_disabled()
        expect(unconfirmed.locator("[data-open-send=author]")).to_be_disabled()
        expect(unconfirmed.locator("[data-send-status]")).to_contain_text("WB не подтвердил, что вопрос без ответа")
        assert not sent
        ROWS.remove(unknown)
        page.locator("#questionStatusFilter").select_option("false")
        page.locator("#workspaceSearch").fill("Лампа")
        page.locator("[data-question-mode=products]").click()
        expect(page.locator("[data-question-product]")).to_have_count(2)
        page.locator('[data-question-product="22"]').click()
        expect(page.locator("[data-question-id]")).to_have_count(2)
        expect(page.locator("#articleFilter")).to_be_hidden()
        page.locator("[data-question-more]").click()
        page.locator("#articleFilter").fill("L22")
        filters = page.locator("dialog#questionExtraFilters[open]")
        expect(page.locator("[data-question-product]")).to_have_count(2)
        filters.locator("[data-apply-extra]").click()
        expect(filters).to_be_hidden()
        expect(page.locator("[data-question-product]")).to_have_count(1)
        assert any(p.endswith("/questions") and q.get("nm_id") == "22" and q.get("answered") == "false"
                   and q.get("article") == "L22" for p, q in calls)
        card = page.locator("[data-question-id=same]")
        expect(card.locator("[data-draft-text]")).to_be_hidden()
        card.locator("[data-draft-editor] summary").click()
        card.locator("[data-draft-text]").fill("Черновик для кабинета A")
        before_refresh = sum(path.endswith("/meta") for path, _ in calls)
        page.evaluate("window.refreshQuestionFixture()")
        assert sum(path.endswith("/meta") for path, _ in calls) == before_refresh + 1
        expect(card.locator("[data-draft-text]")).to_be_focused()
        card.locator("[data-open-question]").click()
        expect(page.locator(".question-facts")).to_contain_text("24 Вт")
        expect(page.locator(".question-facts")).to_contain_text("L22")
        expect(page.locator("[data-draft-text]")).to_have_value("Черновик для кабинета A")
        page.locator("[data-account-tab=b]").click()
        expect(page.locator("[data-question-id=same]")).to_contain_text("Вопрос same · b")
        expect(page.locator("[data-draft-text]")).to_have_value("")
        page.locator("[data-account-tab=a]").click()
        expect(page.locator(".question-facts")).to_be_visible()
        expect(page.locator("[data-draft-text]")).to_have_value("Черновик для кабинета A")
        page.locator("[data-question-list]").click()
        expect(page.locator("[data-question-id]")).to_have_count(2)
        expect(page.locator('[data-question-product="22"]')).to_have_attribute("aria-pressed", "true")
        expect(page.locator("[data-question-more]")).to_have_text("Ещё фильтры · 1")
        page.locator("[data-question-more]").click()
        expect(filters.locator("#articleFilter")).to_have_value("L22")
        filters.locator("[data-close-extra]").click()
        expect(filters).to_be_hidden()
        page.locator("[data-open-question=next]").click()
        page.go_back()
        expect(page.locator("[data-open-question=next]")).to_be_focused()
        page.goto(ORIGIN + "/workspace?section=questions&account_id=a&question_id=answered")
        expect(page.locator(".question-facts")).to_be_visible()
        expect(page.locator("[data-question-id=answered]")).to_contain_text("Ответ продавца")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        for key, audience in (("q0", "author"), ("q1", "public")):
            page.goto(ORIGIN + "/workspace?section=questions&account_id=a&question_id=" + key)
            editor = page.locator("[data-draft-editor]")
            editor.locator("summary").click()
            editor.locator("[data-question-templates]").click()
            page.locator(".qt-insert").click()
            expect(editor.locator("textarea")).to_have_value("В комплекте есть инструкция.")
            editor.locator("textarea").fill("Прочитайте инструкцию на странице 2.")
            editor.locator("[data-open-send=author]").click()
            expect(editor.locator("[data-decline-label]")).to_be_visible()
            editor.locator("[data-send-confirmation]").fill(key)
            if audience == "author":
                size = len(sent)
                editor.locator("[data-confirm-send]").click()
                expect(editor.locator("[data-send-status]")).to_contain_text("подтвердите отклонение")
                assert len(sent) == size
                editor.locator("[data-decline-check]").check()
            else:
                editor.locator("[data-open-send=public]").click()
                expect(editor.locator("[data-decline-label]")).to_be_hidden()
                expect(editor.locator("[data-send-confirmation]")).to_have_value("")
                editor.locator("[data-send-confirmation]").fill(key)
            editor.locator("[data-confirm-send]").click()
            expect(editor.locator("[data-send-status]")).to_contain_text("WB подтвердил")
            expect(editor.locator("[data-open-send=public]")).to_be_disabled()
            expect(editor.locator("[data-open-send=author]")).to_be_disabled()
            assert sent[-1] == {"text": "Прочитайте инструкцию на странице 2.", "confirmation": key,
                                "audience": audience, "acknowledge_decline": audience == "author"}
        browser.close()
    assert not errors, errors
    assert not unexpected, unexpected
    print("question_workspace_ui=ok")


if __name__ == "__main__":
    run()
