"""Rendered workspace against the real read-only routes and an isolated database."""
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
from app.models import Account, ItemRatingSnapshot, SyncState
from app.reporting import get_report_db
from workspace_browser_fixture import workspace_page

ROOT = Path(__file__).resolve().parents[1]


def test_rating_browser(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    expect = pw.expect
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
    app = FastAPI()
    app.include_router(workspace_modules.router)
    app.include_router(product_analytics.router)

    def database():
        with sessions() as db:
            yield db

    app.dependency_overrides[workspace_modules.get_workspace_db] = database
    app.dependency_overrides[get_report_db] = database
    errors = []
    with TestClient(app) as client, pw.sync_playwright() as runner:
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
            response = client.get(url.path + "?" + url.query)
            if response.status_code != 200:
                errors.append((url.path, response.status_code))
            return route.fulfill(status=response.status_code, content_type="application/json", body=response.content)

        browser = runner.chromium.launch()
        page = browser.new_page(timezone_id="America/New_York", viewport={"width":1366,"height":768})
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", serve)
        page.set_default_timeout(6000)
        page.goto("http://ratings.test/workspace?section=analytics&panel=products&account_id=zhelezoglo")
        fold = page.locator("details.an-ratings")
        expect(fold).to_be_visible()
        fold.locator(":scope > summary").click()
        expect(fold.locator("[data-rating-total]")).to_have_text("1–25 из 31")
        warning = fold.locator("[data-rating-warning]")
        expect(warning).to_contain_text("05:05 МСК")
        expect(warning).to_contain_text("06:06 МСК")
        assert "private" not in warning.inner_text()
        fold.locator("[data-rating-next]").click()
        expect(fold.locator("[data-rating-row]")).to_have_count(6)
        expect(fold.locator("[data-rating-next]")).to_be_disabled()
        fold.locator("[data-rating-prev]").click()
        expect(fold.locator("[data-rating-row]")).to_have_count(25)
        search = fold.locator("[data-rating-search]")
        search.fill("ЛАМПА")
        expect(fold.locator("[data-rating-row]")).to_have_count(1)
        entry = fold.locator('[data-rating-row="10031"]')
        entry.locator("summary").click()
        expect(entry.locator("[data-rating-stars] strong")).to_have_text(["42","—","—","—","0"])
        expect(entry).to_contain_text("07.12.2025 – 06.12.2026")
        expect(entry.locator("img")).to_have_count(0)
        for width in (1366, 390):
            page.set_viewport_size({"width":width,"height":780})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert fold.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        search.fill("987654")
        search.press("Enter")
        expect(fold).to_contain_text("Совпадений нет")
        assert not errors, errors
        browser.close()
    engine.dispose()
