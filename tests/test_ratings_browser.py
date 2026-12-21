"""Rendered workspace against the real read-only routes and an isolated database."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import product_analytics, workspace_modules
from app.database import Base
from app.models import Account, ItemRatingSnapshot, ProductSnapshot, SyncState
from app.seller_feedback_repository import upsert_fg_snapshot
from app.reporting import get_report_db
from workspace_browser_fixture import workspace_page

ROOT = Path(__file__).resolve().parents[1]


RATINGS = "/api/workspace/analytics/ratings"


@pytest.fixture
def rating_client(tmp_path, two_synthetic_accounts):
    engine = create_engine(f"sqlite:///{tmp_path / 'ratings.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions.begin() as db:
        cabinet = "zhelezoglo"
        now = datetime(2026, 12, 7, 2, 5, tzinfo=timezone.utc)
        db.add(Account(id=cabinet, name="Тест", enabled=True, token_env="MOCK"))
        db.add(SyncState(account_id=cabinet, source="item_rating_api", last_success_at=now,
                         last_sync_at=now.replace(hour=3, minute=6), status="error", last_error="private"))
        for n in range(1, 32):
            db.add(ItemRatingSnapshot(account_id=cabinet, nm_id=str(10000+n),
                    title=f"Товар {n}" if n < 31 else "Лампа <img src=x> " + "я"*100,
                    feedback_count=101-n, feedback_rating=4.75, disqualified=0,
                    one_star=0, five_star=42, period_start="2025-12-07", period_end="2026-12-06",
                    observed_at=now))
        db.add(ProductSnapshot(account_id=cabinet, nm_id="10031", card_json=json.dumps(
            {"nm_id": "10031", "subject": "Свет", "title": "Лампа <img src=x> " + "я"*100})))
        upsert_fg_snapshot(db, cabinet, "10031", 51, 42, now, 1, True, counted_stars=[0, 0, 1, 1, 40])
    app = FastAPI()
    app.include_router(workspace_modules.router)
    app.include_router(product_analytics.router)

    def database():
        with sessions() as db:
            yield db

    app.dependency_overrides[workspace_modules.get_workspace_db] = database
    app.dependency_overrides[get_report_db] = database
    try:
        with TestClient(app) as client:
            yield client
    finally:
        engine.dispose()


def test_saved_ratings_api_remains_available(rating_client):
    def ratings(**params):
        response = rating_client.get(RATINGS, params={"account_id": "zhelezoglo", **params})
        assert response.status_code == 200 and "private" not in response.text
        return response.json()

    first = ratings()
    assert first["total"] == 31 and len(first["items"]) == first["limit"] == 25
    assert first["sources"][0]["status"] == "error"
    assert first["sources"][0]["last_success_at"] == "2026-12-07T02:05:00+00:00"
    rest = ratings(offset=25)
    assert len(rest["items"]) == 6
    assert len({row["nm_id"] for row in first["items"] + rest["items"]}) == 31
    item, = ratings(q="ЛАМПА")["items"]
    assert item["nm_id"] == "10031" and item["feedback_rating"] == 4.75
    assert item["stars"] == [0, None, None, None, 42]
    assert (item["period_start"], item["period_end"]) == ("2025-12-07", "2026-12-06")
    assert ratings(q="987654")["items"] == []


@pytest.fixture
def ratings_page(rating_client):
    pw = pytest.importorskip("playwright.sync_api")
    errors, requests = [], []
    with pw.sync_playwright() as runner:
        def serve(route):
            url = urlsplit(route.request.url)
            if url.hostname != "ratings.test" or route.request.method != "GET":
                errors.append("unexpected network request")
                return route.abort()
            if url.path == "/api/auth/me":
                return route.fulfill(json={"setup_required": False, "user": {"id":1,"role":"manager"}})
            if url.path == "/workspace":
                return route.fulfill(content_type="text/html; charset=utf-8", body=workspace_page(ROOT))
            if url.path.startswith("/static/"):
                return route.fulfill(path=ROOT / "app/static" / Path(url.path).name)
            if url.path == "/favicon.ico":
                return route.fulfill(status=204)
            requests.append(url.path)
            response = rating_client.get(url.path + "?" + url.query)
            if response.status_code != 200:
                errors.append((url.path, response.status_code))
            return route.fulfill(status=response.status_code, content_type="application/json", body=response.content)

        browser = runner.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        page = browser.new_page(timezone_id="America/New_York", service_workers="block", viewport={"width":1366,"height":768})
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", serve)
        page.set_default_timeout(6000)
        try:
            yield page, requests, pw.expect
        finally:
            browser.close()
        assert not errors, errors


def test_rating_browser(ratings_page):
    page, requests, expect = ratings_page
    page.goto("http://ratings.test/workspace?section=analytics&panel=products&account_id=zhelezoglo")
    main = page.locator("[data-an-main]")
    fg = main.locator("[data-fg-panel]")
    expect(main.locator("[data-an-buyouts]")).to_be_visible()
    expect(fg.locator("[data-fg-total]")).to_have_text("51")
    expect(fg.locator("[data-fg-counted]")).to_have_text("42")
    expect(fg.locator("tbody")).to_contain_text("Лампа <img src=x>")
    expect(fg.locator("img")).to_have_count(0)
    expect(page.locator("details.an-ratings, [data-rating-snapshot], [data-an-source-heading], "
                        "[data-an-setting=sourceKind]")).to_have_count(0)
    for label in ("Исходные записи", "Как учитываются возвраты", "Последний сохранённый рейтинг товаров WB API"):
        expect(page.locator("#content")).not_to_contain_text(label)
    for width in (1366, 390):
        page.set_viewport_size({"width":width,"height":780})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert fg.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    search = fg.locator("[data-fg-search]")
    search.fill("987654")
    expect(fg.locator("[data-fg-trend]")).to_have_count(0)
    expect(fg).to_contain_text("товары не найдены")
    search.fill("ЛАМПА")
    fg.locator('[data-fg-trend="10031"]').click()
    expect(fg.locator(".fg-stars-row b")).to_have_text(["40", "1", "1", "0", "0"])
    main.locator("[data-an-setting=metric]").select_option("return_rate_pct")
    expect(main.locator(".an-kpis")).to_contain_text("Доля возвратов")
    assert "/api/analytics/products" in requests and "/api/analytics/products/fg" in requests
    assert RATINGS not in requests


def test_ratings_sheet_layout(ratings_page):
    """Populate 12 columns without depending on live inventory or rating feeds."""
    page, _, expect = ratings_page
    names = ("Настольная лампа Alba", "Чайник электрический", "Блендер со стеклянной чашей",
             "Наушники беспроводные", "Зарядное устройство", "Органайзер для проводов")
    items = [dict(account_id="zhelezoglo", nm_id=str(100000101+n),
                  product_name=f"{names[n % len(names)]} · {n//len(names)+1}",
                  full=dict(date="2026-12-07", total_count=1501+n, counted_count=1423+n,
                            counted_stars=[1, 2, 10, 87, 1323+n]),
                  metrics=dict(public_rating=4.8, public_count=1495+n, wb_rating=4.75,
                               wb_count=913+n, updated_at="2026-12-07T02:05:00Z",
                               wb_stock=107+n, seller_stock=n)) for n in range(18)]
    totals = dict(products=len(items), covered_products=len(items),
                  total_count=sum(r["full"]["total_count"] for r in items),
                  counted_count=sum(r["full"]["counted_count"] for r in items))

    def sheet(route):
        assert route.request.method == "GET"
        route.fulfill(json=dict(items=items, totals=totals, total=len(items), page=1, pages=1))

    page.route("http://ratings.test/api/analytics/products/fg?*", sheet)
    page.goto("http://ratings.test/workspace?section=analytics&panel=products&account_id=zhelezoglo")
    wrap = page.locator("[data-fg-panel] .fg-table-wrap")
    expect(wrap.locator(".fg-result thead th[scope=col]")).to_have_count(12)
    expect(wrap.locator("tbody tr")).to_have_count(len(items))
    expect(wrap.locator("tbody tr").first.locator("td")).to_have_text([
        items[0]["product_name"], "Тест", "100000101", "4,8", "1 495", "1 501",
        "1 423", "4,75", "913", "07.12.2026 05:05", "107", "0"])
    evidence = os.getenv("ALIGN_EVIDENCE")

    def snapshot(label):
        if evidence:
            target = Path(evidence)
            target.mkdir(parents=True, exist_ok=True)
            page.mouse.move(width - 2, 1)
            wrap.evaluate("""box => window.scrollBy({top:box.getBoundingClientRect().top-220, behavior:'instant'})""")
            wrap.screenshot(path=target / f"ratings-{width}-{label}.png", animations="disabled")

    def scroll(end=False, down=False):
        wrap.evaluate("""async (box, [end, down]) => {
            box.scrollTo({left: end ? box.scrollWidth : 0, top: down ? 160 : 0, behavior:'instant'});
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        }""", [end, down])

    for width in (1920, 1366, 1024, 820, 600, 390, 320):
        page.set_viewport_size({"width":width, "height":840})
        scroll()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
        assert wrap.evaluate("""box => {
            const head = [...box.querySelectorAll('thead th')];
            const rows = [...box.querySelectorAll('tbody tr')];
            const fits = cell => cell.scrollWidth <= cell.clientWidth + 1 &&
                                 cell.scrollHeight <= cell.clientHeight + 1;
            return box.scrollHeight > box.clientHeight && head.every(fits) && rows.every(row =>
                row.cells.length === 12 && [...row.cells].every((cell, i) => fits(cell) &&
                Math.abs(cell.getBoundingClientRect().left - head[i].getBoundingClientRect().left) < 1 &&
                Math.abs(cell.offsetWidth - head[i].offsetWidth) <= 1));
        }"""), width
        snapshot("grid")
        scroll(end=True, down=True)
        assert wrap.evaluate("""box => {
            const head = [...box.querySelectorAll('thead th')];
            const first = box.querySelector('tbody tr').cells;
            const rect = box.getBoundingClientRect();
            const pinned = [420, 680, 920].filter(n => n <= box.clientWidth).length;
            let x = rect.left + box.clientLeft;
            for (let i=0; i<pinned; i++) {
                if ([head[i], first[i]].some(c => Math.abs(c.getBoundingClientRect().left-x)>1)) return false;
                x += head[i].getBoundingClientRect().width;
            }
            return box.scrollTop > 0 && head.every(h =>
                Math.abs(h.getBoundingClientRect().top-rect.top-box.clientTop)<=1) &&
                Math.abs(head.at(-1).getBoundingClientRect().right-rect.left-box.clientLeft-box.clientWidth)<=1;
        }"""), width
        snapshot("scrolled")
        scroll()
        trigger = wrap.locator(".fg-sku-button").first
        trigger.click()
        detail = wrap.locator(".fg-detail-row > td[colspan='12'] .fg-trend-panel")
        expect(detail.locator(".fg-stars-row")).to_have_count(5)
        scroll(end=True)
        assert detail.evaluate("""panel => {
            const box = panel.closest('.fg-table-wrap'), r = panel.getBoundingClientRect();
            const left = box.getBoundingClientRect().left + box.clientLeft;
            box.scrollTop += r.top - box.querySelector('th').getBoundingClientRect().bottom;
            return r.left >= left - 1 && r.right <= left + box.clientWidth + 1 &&
                panel.scrollWidth <= panel.clientWidth + 1;
        }"""), width
        snapshot("detail")
        scroll()
        trigger.click()
        expect(detail).to_have_count(0)
