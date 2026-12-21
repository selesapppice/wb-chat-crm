"""List freshness through the real workspace routes, with exclusively local test data."""
import asyncio
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.feedback_paging import sync_feedback_pages
from app.internal_adapters import QUESTIONS_PATH, REVIEWS_PATH, SELLER_REVIEWS_HOST
from app.internal_bridge import ingest, pair
from app.models import Account, SyncState
from app.workspace_modules import get_workspace_db, router
from workspace_browser_fixture import workspace_page


ROOT = Path(__file__).resolve().parents[1]
CABINET = "zhelezoglo"


def stamp(hour, day=5):
    return datetime(2026, 12, day, hour, tzinfo=timezone.utc)


def observation(db, account, key, path, hour, response):
    event = f"{account}-{key}-{hour}"
    return ingest(db, {"account_id": account, "supplier_id": account, "event_id": event,
                       "source_key": key, "observed_at": stamp(hour).isoformat(),
                       "request": {"method": "GET", "host": SELLER_REVIEWS_HOST, "path": path}, "response": response},
                  allowed_hosts={SELLER_REVIEWS_HOST}, max_bytes=100000)


def test_catalog_freshness_by_source_cabinet_and_checkpoint(tmp_path, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    monkeypatch.setattr("app.internal_bridge.utcnow", lambda: stamp(23))
    engine = create_engine(f"sqlite:///{tmp_path / 'catalog.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as db:
        db.add_all([Account(id=CABINET, name="Железогло", token_env="TEST"),
                    Account(id="darashina", name="Дарашина", token_env="TEST")])
        db.commit()
        pair(db, CABINET, CABINET)
        pair(db, "darashina", "darashina")
        review_body = {"data": {"feedbacks": [
            {"id": "review", "productInfo": {"nmId": "111"}, "feedbackInfo": {"feedbackText": "Сохранённый отзыв"}}]}}
        assert observation(db, CABINET, "feedback_internal", REVIEWS_PATH, 9, review_body)[0]
        assert not observation(db, CABINET, "feedback_internal", REVIEWS_PATH, 14, review_body)[0]
        observation(db, CABINET, "questions_internal", QUESTIONS_PATH, 10, {"data": {"questions": [
            {"id": "question", "productInfo": {"nmId": "111"}, "questionInfo": {"text": "Сохранённый вопрос"}}]}})
        observation(db, CABINET, "feedback_internal", QUESTIONS_PATH, 20, {})
        observation(db, "darashina", "questions_internal", QUESTIONS_PATH, 8, {"data": {"questions": [
            {"id": "question", "questionInfo": {"text": "Вопрос другого кабинета"}}]}})

    async def empty(**_):
        return []

    async def fail(**_):
        raise RuntimeError("local fixture")

    def run(db, source, reader, time, budget):
        return asyncio.run(sync_feedback_pages(db, CABINET, source, reader, lambda *_: False,
                                               page_budget=budget, now=time))

    with sessions() as db:
        # A completed pass predates a new full history scan with one saved page and a failure.
        prior = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
        run(db, "feedbacks", empty, prior, 2)
        run(db, "feedbacks", empty, stamp(15), 1)
        assert run(db, "feedbacks", fail, stamp(16), 1)["error"]
        run(db, "questions", empty, stamp(11), 1)

    app = FastAPI()
    app.include_router(router)

    def database():
        with sessions() as db:
            yield db

    def finish_review_sync():
        with sessions() as db:
            for _ in range(4):
                result = run(db, "feedbacks", empty, stamp(18), 4)
                if not result.get("partial"):
                    break
            assert db.scalar(select(SyncState.status).where(SyncState.source == "feedbacks")) == "success"

    app.dependency_overrides[get_workspace_db] = database
    errors = []
    with TestClient(app) as client, playwright.sync_playwright() as pw:
        def intercept(route):
            url = urlsplit(route.request.url)
            if url.hostname != "catalog.test" or route.request.method != "GET":
                errors.append("unexpected request")
                return route.abort()
            if url.path == "/api/auth/me":
                assert route.request.headers.get("x-crm-user") == "1"
                return route.fulfill(json={"setup_required": False, "user": {"id": 1, "role": "manager"}})
            if url.path == "/workspace":
                return route.fulfill(content_type="text/html; charset=utf-8", body=workspace_page(ROOT))
            if url.path.startswith("/static/"):
                return route.fulfill(path=ROOT / "app/static" / Path(url.path).name)
            if url.path == "/favicon.ico":
                return route.fulfill(status=204)
            if url.path in {"/api/workspace/meta", "/api/workspace/reviews", "/api/workspace/questions",
                            "/api/workspace/question-products", "/api/workspace/returns"}:
                response = client.get(url.path + "?" + url.query)
                response.raise_for_status()
                return route.fulfill(content_type="application/json", body=response.content)
            errors.append(url.path)
            route.abort()

        browser = pw.chromium.launch()
        page = browser.new_page(timezone_id="America/New_York")
        page.set_default_timeout(5000)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", intercept)
        page.clock.install()
        page.goto("http://catalog.test/workspace?section=reviews&account_id=zhelezoglo")
        note = page.locator("#sourceNote")
        content = page.locator("#content")
        expect = playwright.expect
        expect(content).to_contain_text("Сохранённый отзыв")
        expect(note).to_contain_text("Показаны сохранённые отзывы. Сбой обновления через WB API. Догрузка истории приостановлена.")
        for label, hour in (("последнее успешное обновление", "15:00"), ("Последняя попытка", "19:00"),
                            ("Страниц сохранено: 1 · последняя", "18:00"), ("последнее наблюдение", "17:00")):
            expect(note).to_contain_text(re.compile(re.escape(label) + "[^·]*?" + hour + " МСК"))
        expect(note).not_to_contain_text("23:00")

        # Persist an actual completed checkpoint; drive the page's ordinary poll while search retains focus.
        search = page.locator("#workspaceSearch")
        search.focus()
        with ThreadPoolExecutor(max_workers=1) as worker:
            worker.submit(finish_review_sync).result()
        page.clock.fast_forward(30001)
        expect(note).to_contain_text("21:00 МСК")
        expect(note).not_to_contain_text("Догрузка")
        expect(note).not_to_contain_text("Сбой")
        expect(note).to_contain_text("17:00 МСК")
        expect(search).to_be_focused()
        expect(content).to_contain_text("Сохранённый отзыв")
        consultant = page.get_by_role("button", name="Консультант", exact=True)
        complaint = page.get_by_role("button", name="Пожаловаться на отзыв", exact=True)
        expect(consultant).to_be_visible()
        expect(consultant).to_be_disabled()
        expect(complaint).to_have_count(0)
        page.get_by_role("link", name="Открыть отзыв").click()
        expect(complaint).to_be_visible()
        expect(complaint).to_be_disabled()
        expect(page.locator("#manualComplaintHint")).to_have_text("Ожидает подключения к WB")

        page.locator('[data-section="questions"]').click()
        expect(content).to_contain_text("Сохранённый вопрос")
        expect(consultant).to_be_visible()
        expect(consultant).to_be_disabled()
        expect(complaint).to_have_count(0)
        expect(note).to_contain_text("Догрузка истории продолжается.")
        expect(note).to_contain_text("Страниц сохранено: 1")
        expect(note).to_contain_text("13:00 МСК")
        expect(note).not_to_contain_text("17:00 МСК")
        page.locator('[data-question-mode="products"]').click()
        expect(content.locator(".review-columns")).to_contain_text("Сохранённый вопрос")
        expect(note).to_contain_text("Догрузка истории продолжается.")
        page.locator('[data-account-tab="darashina"]').click()
        if page.locator('[data-section="questions"]').get_attribute("aria-current") != "page":
            page.locator('[data-section="questions"]').click()
        expect(content).to_contain_text("Вопрос другого кабинета")
        expect(note).to_contain_text("11:00 МСК")
        expect(note).not_to_contain_text("13:00 МСК")
        expect(note).not_to_contain_text("Догрузка")
        expect(note).to_contain_text("пока не подтверждено")
        page.locator('[data-section="returns"]').click()
        expect(consultant).to_have_count(0)
        expect(complaint).to_have_count(0)
        assert not errors
        browser.close()
    engine.dispose()
