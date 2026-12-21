"""Exercise analytics navigation and source links with synthetic responses in Chromium."""
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
from workspace_browser_fixture import workspace_page


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://analytics-fixture.test"
FACTS = dict(reviews=6, negative_reviews=2, return_claims=1, approved_claims=0, rejected_claims=0,
             operations=2, reports=2, amount_kopecks=12550, refund_amount_kopecks=0, negative_share_pct=100, expense_share_pct=100)
COUNTS = dict(chat=1, review=2, question=1, total=4, covered_negative=1)


def product_data(q):
    source = {"kind": "operation", "type_label": "Замена", "account_id": "b", "article": "101",
              "report_id": "7", "operation_id": "9", "href": "/?account_id=b&chat_id=3&report_id=7&operation_id=9",
              "day": "2026-12-05", "amount_kopecks": 12550}
    return {"totals": FACTS, "by_account": [{"account_id": "b", "account_name": "Второй", **FACTS}],
            "by_category": [{"category": "Посуда", **FACTS}, {"category": None, **FACTS}],
            "by_product": [{"article": "101", "product_name": "Чашка", **FACTS}], "by_day": [{"date": "2026-12-05", **FACTS}],
            "expense_types": [{"label": "Замена товара", "count": 2, "amount_kopecks": 12550}],
            "return_reasons": [{"label": "Брак", "count": 1, "share_pct": 100}], "negative_reasons": {"primary": [], "additional": []},
            "sources": {"items": [source], "page": int(q.get("page", 1)), "total": 22}, "scope": "Сохранённые операции.",
            "unavailable": {"net_loss_kopecks": "Для расчёта чистых потерь нет согласованной формулы."}}


def run():
    calls, unexpected, errors = [], [], []

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        p = url.path
        if req.method != "GET" or url.hostname != "analytics-fixture.test":
            unexpected.append((req.method, url.hostname))
            return route.abort()
        if p == "/workspace":
            return route.fulfill(content_type="text/html; charset=utf-8", body=workspace_page(ROOT))
        if p.startswith("/static/"):
            return route.fulfill(path=ROOT / "app/static" / Path(p).name)
        if p == "/favicon.ico":
            return route.fulfill(status=204)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        calls.append((p, q))
        if p == "/api/workspace/meta":
            data = {"accounts": [{"id": a, "name": n} for a,n in [("a","Первый"),("b","Второй")]], "mode": "demo", "sources": []}
        elif p == "/api/analytics/products":
            data = product_data(q)
        elif p == "/api/analytics/products/fg":
            full = {"total_count":108,"counted_count":100,"counted_stars":None if q.get("period")=="all" else [0,0,0,20,80],"date":"2026-12-05"}
            data = {"items":[{"account_id":"b","nm_id":"101","product_name":"Чашка","category":"Посуда","full":full,
                    "sample":{"total_count":2,"counted_count":1,"counted_stars":[1,0,0,0,0]}}], "category_options":["Посуда"],
                    "total":1,"totals":{"products":1,"covered_products":1,"total_count":108,"counted_count":100},"page":1,"has_more":False}
        elif p == "/api/workspace/seller-feedback-trend":
            data = {"items":[{"account_id":"b","nm_id":"101","date":"2026-12-05","total_count":108,"counted_count":100}]}
        elif p == "/api/workspace/analytics/products/feedbacks":
            data = {"total":1,"page":1,"pages":1,"items":[{"account_id":"b","nm_id":"101","feedback_id":"SRC",
                    "published_at":"2026-12-04T22:00:00","rating":1,"counted":True,
                    "href":"/workspace?section=reviews&account_id=b&feedback_id=SRC"}]}
        elif p == "/api/workspace/reviews" and q.get("feedback_id") == "SRC":
            data = {"items":[{"account_id":"b","nm_id":"101","feedback_id":"SRC","product_name":"Первичный отзыв Seller",
                    "text":"Проверка точного отзыва","rating":1}]}
        elif p == "/api/workspace/analytics":
            data = {"item_ratings": [], "seller_feedback_by_product": [], "seller_feedback_full_by_product": [],
                    "ratings": [], "complaint_statuses": [], "sources": [], "counts": {}, "return_statuses_raw": [], "return_reasons": [], "feed_statuses": []}
        elif p == "/api/report-summary":
            data={"reviews": {}, "returns": {}, "employees": [], "products": []}
        elif p == "/api/workspace/analytics/staff":
            data = {"totals": COUNTS, "employees": [{"employee_id": 14, "employee_name": "Анна", **COUNTS, "read_chats": 2}],
                    "timeline": [{"date": "2026-12-05", **COUNTS}], "page": 1, "total_items": 1,
                    "items":[{"kind":"review","account_id":"b","employee_name":"Анна","at":"2026-12-04T22:00:00Z",
                              "evidence":"Ответ сохранён","source_id":"R9","href":"/workspace?section=reviews&account_id=b&feedback_id=R9"}],
                    "coverage":{"percent": None, "complete": False}}
        elif p == "/api/workspace/orders":
            data = {"official_items": [], "items": [], "feed_total": 0, "official_total": 0}
        elif p == "/api/workspace/analytics/overview":
            data={"values":{},"timeline":[],"by_account":[],"chats":{},"interval":"day","undated":{}}
        elif p == "/api/workspace/analytics/overview/records":
            data={"items":[],"total":0,"page":1,"page_size":25}
        else:
            unexpected.append(p)
            return route.abort()
        return route.fulfill(content_type="application/json", body=json.dumps(data))

    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        page=browser.new_page(viewport={"width":1280,"height":820}, timezone_id="America/New_York")
        page.route("**/*", serve)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(ORIGIN+"/workspace?section=analytics&panel=products&account_id=all")
        main=page.locator("[data-an-main]")
        expect(main.get_by_role("heading",name="Кабинеты")).to_be_visible()
        page.set_viewport_size({"width":390,"height":844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Product analytics overflowed on a phone"
        page.set_viewport_size({"width":1280,"height":820})
        expect(page.get_by_role("heading", name="Отзывы Seller по товарам · F и G")).to_be_visible()
        main.locator("[data-fg-trend]").click()
        expect(main.locator(".fg-trend-panel")).to_contain_text("распределение не сохранено")
        expect(main.locator(".fg-trend-panel")).to_contain_text("1,00")
        main.get_by_role("button",name="Второй",exact=True).click()
        main.get_by_role("button",name="Посуда").click()
        main.get_by_role("button",name="Чашка").click()
        expect(main.get_by_role("heading", name="Чашка")).to_be_visible()
        assert any(p.endswith("/products") and q["account_id"]=="b" and q.get("article")=="101" and q.get("category")=="Посуда" for p,q in calls)
        expect(main.locator("a[href*='operation_id=9']")).to_have_count(1)
        main.get_by_label("Показатель").select_option("amount_kopecks")
        expect(main.get_by_role("heading",name="Сумма операций по дням")).to_be_visible()
        main.get_by_role("button",name="Далее").click()
        expect(main.get_by_text("2 из 2")).to_be_visible()
        page.get_by_label("Период", exact=True).select_option("week")
        page.get_by_label("Дата в периоде").fill("2026-12-05")
        expect(page.locator("#sourceNote")).to_contain_text("30.11.2026 — 06.12.2026")
        page.reload()
        expect(main.get_by_role("heading",name="Чашка")).to_be_visible()
        expect(main.get_by_label("Показатель")).to_have_value("amount_kopecks")
        fg = main.locator("#seller-fg")
        expect(fg.locator("[data-fg-total]")).to_have_text("108")
        fg.locator("[data-fg-trend]").click()
        expect(fg.get_by_text("4,80",exact=False)).to_be_visible()
        expect(fg.get_by_text("1,00",exact=False)).to_be_visible()
        expect(fg.get_by_text("Оценки полного среза",exact=False)).to_be_visible()
        fg.get_by_role("button",name="Открыть выборку G",exact=False).click()
        expect(fg.locator("[data-fg-source]")).to_be_visible()
        last = {p:q for p,q in calls}
        assert last["/api/analytics/products/fg"].items() >= {"account_id":"b","category":"Посуда","article":"101",
                    "period":"week","date_from":"2026-11-30","date_to":"2026-12-06"}.items()
        for endpoint in ("/api/workspace/seller-feedback-trend","/api/workspace/analytics/products/feedbacks"):
            assert last[endpoint].items() >= {"account_id":"b","nm_id":"101","date_from":"2026-11-30","date_to":"2026-12-06"}.items()
        assert last["/api/workspace/analytics/products/feedbacks"]["sample"] == "G"
        fg.locator("[data-fg-source]").click()
        expect(page.get_by_role("heading",name="Первичный отзыв Seller")).to_be_visible()
        page.get_by_role("link",name="Назад к аналитике",exact=False).click()
        expect(fg.locator("[data-fg-source]")).to_be_visible()
        expect(page.locator("[data-account-tab=a]")).to_have_attribute("aria-selected","true")
        expect(page.get_by_label("Показатели по кабинету")).to_have_value("all")
        page.locator("[data-analytics-tab=staff]").click()
        main.get_by_role("button",name="Анна").click()
        expect(main.get_by_role("heading",name="Анна")).to_be_visible()
        expect(main.get_by_text("05.12.2026",exact=True).last).to_be_visible()
        expect(main.locator("a[href*='feedback_id=R9']")).to_have_count(1)
        main.locator("[data-an-setting=measure]").select_option("read")
        page.wait_for_function("document.querySelector('[data-an-main]').getAttribute('aria-busy') !== 'true'")
        assert any(p.endswith("/staff") and q.get("measure")=="read" and q.get("employee_id")=="14" for p,q in calls)
        assert any(p.endswith("/staff") and q.get("employee_id")=="14" and q["account_id"]=="all" and q.get("date_from")=="2026-11-30" for p,q in calls)
        page.get_by_label("Период", exact=True).select_option("custom")
        page.locator("[name=from]").fill("2026-12-02")
        page.locator("[name=to]").fill("2026-12-04")
        page.get_by_role("button",name="Применить").click()
        expect(page.locator("#sourceNote")).to_contain_text("02.12.2026 — 04.12.2026")
        page.get_by_label("Период",exact=True).select_option("shift")
        expect(main.get_by_role("heading",name="Работа за смену")).to_be_visible()
        page.get_by_label("Начало смены").fill("2026-12-03T22:00")
        page.get_by_label("Конец смены").fill("2026-12-04T06:00")
        page.get_by_role("button",name="Применить").click()
        expect(main.get_by_role("heading",name="Анна")).to_be_visible()
        assert any(q.get("shift_from")=="2026-12-03T22:00" and q.get("shift_to")=="2026-12-04T06:00" for _,q in calls)
        page.get_by_label("Показатели по кабинету").select_option("b")
        expect(page.locator("[data-account-tab=a]")).to_have_attribute("aria-selected","true")
        expect(main.get_by_role("heading",name="Работа сотрудников")).to_be_visible()
        page.set_viewport_size({"width":390,"height":844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Staff analytics overflowed on a phone"
        page.set_viewport_size({"width":1280,"height":820})
        page.locator("[data-analytics-tab=reviews]").click()
        expect(page.get_by_role("heading",name="Средняя оценка по неделям")).to_be_visible()
        assert any(p=="/api/report-summary" and q.get("date_from")=="2026-12-02" for p,q in calls)
        page.locator("[data-analytics-tab=returns]").click()
        expect(page.get_by_role("heading",name="Причины заявок за период")).to_be_visible()
        expect(page.locator("[data-an-legacy]")).to_contain_text("Брак")
        page.get_by_text("Срезы за всё время", exact=True).click()
        expect(page.get_by_role("heading",name="Статусы сохранённой ленты заказов")).to_be_visible()
        calls.clear()
        page.locator("[data-analytics-tab=overview]").click()
        page.wait_for_function("document.querySelector('[data-analytics-tab=overview]').classList.contains('active')")
        page.wait_for_timeout(120)
        assert not any(p in ("/api/report-summary","/api/workspace/analytics") for p,_ in calls)
        page.goto(ORIGIN+"/workspace?section=orders&account_id=a&srid=O-1")
        expect(page.get_by_role("heading",name="Заказ с этим SRID не найден в кабинете")).to_be_visible()
        assert any(q.get("srid")=="O-1" and "q" not in q for p,q in calls if p.endswith("orders"))
        page.get_by_label("Поиск по разделу").fill("другой")
        page.wait_for_timeout(380)
        assert any(q.get("q")=="другой" and "srid" not in q for p,q in calls if p.endswith("orders"))
        assert not errors, errors
        assert not unexpected, unexpected
        browser.close()
        print("Chromium: periods, shift, cabinets, drilldown, source links, F/G, exact order and selection persistence passed")


if __name__ == "__main__":
    run()
