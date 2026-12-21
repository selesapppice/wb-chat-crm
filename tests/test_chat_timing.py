"""Exercise import, per-chat revisions and first visible paint on a single offline pilot."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main, secret_store, services, workspace_modules
from app.chat_delivery import delivery_stats, record_committed
from app.config import Settings
from app.database import Base
from read_cabinet_fixture import bind_fixture, fixture_token_for
from app.models import Account, Chat, Message, SyncState, utcnow
from app.negative_feedback import get_negative_db
from app.reporting import get_report_db
from app.wb_client import EventPage


ACCOUNT = "zhelezoglo"
ORIGIN = "http://127.0.0.1:8169"


def test_delivery_clock_ignores_bootstrap_backfills_repeats_and_clock_skew():
    engine = create_engine("sqlite://")
    start = utcnow()
    record_committed(engine, ACCOUNT, [], start, successful=False)
    assert delivery_stats(engine, ACCOUNT)["since"] is None
    record_committed(engine, ACCOUNT, [(1, 1, start)], start, successful=True)
    assert delivery_stats(engine, ACCOUNT)["median_seconds"] is None
    record_committed(engine, ACCOUNT, [(2, 1, start - timedelta(seconds=1)), (3, 1, start),
                                       (4, 1, start + timedelta(seconds=12))],
                     start + timedelta(seconds=5), successful=True)
    record_committed(engine, ACCOUNT, [(3, 1, start)], start + timedelta(seconds=20), successful=True)
    stats = delivery_stats(engine, ACCOUNT)
    assert stats["median_seconds"] == 5 and stats["count"] == 1
    assert delivery_stats(create_engine("sqlite://"), ACCOUNT)["count"] == 0


def test_same_timestamp_reaches_open_chat_and_sources(tmp_path, monkeypatch, sign_in_pilot):
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright, expect
    url = f"sqlite:///{tmp_path / 'synthetic.db'}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    with sessions.begin() as db:
        bind_fixture(db, ACCOUNT)
        db.add(Account(id=ACCOUNT, name="Тестовый · тест", token_env="TEST"))
        db.add(Chat(id=1, account_id=ACCOUNT, wb_chat_id="a", buyer_name="Тест", updated_at=utcnow()))
        db.add(SyncState(account_id=ACCOUNT, source="chat_snapshot", status="success", last_sync_at=utcnow()))
        db.add(Message(id=1, account_id=ACCOUNT, chat_id=1, wb_event_id="old", sender="buyer", text="Старт"))

    def database():
        with sessions() as db:
            yield db

    class Source:
        def __init__(self, *args): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get_events(self, cursor):
            if getattr(self, "served", False):
                return EventPage([], cursor)
            self.served = True
            return EventPage(events, str(int(cursor or 0) + 1))

    settings = Settings(_env_file=None, database_url=url, active_accounts=ACCOUNT, app_mode="live",
                        wb_token_zhelezoglo=fixture_token_for(ACCOUNT), backup_enabled=False, enable_internal_wb_capture=False)
    for dep in (main.get_db, workspace_modules.get_workspace_db, get_negative_db, get_report_db):
        monkeypatch.setitem(main.app.dependency_overrides, dep, database)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(workspace_modules, "get_settings", lambda: settings)
    monkeypatch.setattr(secret_store, "STORE_DIR", tmp_path / "empty")
    monkeypatch.setattr(services, "load_token", lambda *_: None)
    monkeypatch.setattr(services, "WBChatClient", Source)
    client = TestClient(main.app, base_url=ORIGIN)
    cookie = sign_in_pilot(client, sessions, role="manager")
    errors, events = [], []

    def sync():
        with sessions() as db:
            return asyncio.run(services.sync_account(db, settings, ACCOUNT))["events"]

    def serve(route):
        request, parts = route.request, urlsplit(route.request.url)
        if parts.netloc != urlsplit(ORIGIN).netloc or request.method != "GET":
            errors.append((request.method, parts.hostname, parts.path))
            return route.abort()
        client.cookies.clear()  # Verify the browser's cookie, not a fallback from TestClient.
        response = client.get(parts.path + "?" + parts.query, headers=request.all_headers(), follow_redirects=False)
        headers = dict(response.headers)
        headers.pop("content-length", None)
        route.fulfill(status=response.status_code, body=response.content, headers=headers)

    assert sync() == 0
    with sync_playwright() as pw, ThreadPoolExecutor(max_workers=1) as worker:
        browser = pw.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        context = browser.new_context(service_workers="block")
        context.add_cookies([cookie])
        context.route("**/*", serve)
        page = context.new_page()
        page.set_default_timeout(8000)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(ORIGIN + "/")
        expect(page.locator("#messages")).to_contain_text("Старт")
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))")
        stamp = int(utcnow().timestamp() * 1000)
        events.append({"chatID": "a", "sender": "buyer", "eventID": "one", "addTimestamp": stamp,
                       "message": {"text": "Первое сообщение"}})
        assert worker.submit(sync).result() == 1
        expect(page.locator("#messages")).to_contain_text("Первое сообщение")
        page.wait_for_function("() => ChatTiming.stats('zhelezoglo').count === 1")
        events.append(dict(events[0], eventID="two", message={"text": "Второе сообщение"}))
        assert worker.submit(sync).result() == 1
        expect(page.locator("#messages")).to_contain_text("Второе сообщение")
        page.wait_for_function("() => ChatTiming.stats('zhelezoglo').count === 2")
        assert worker.submit(sync).result() == 0
        assert delivery_stats(engine, ACCOUNT)["count"] == 2
        expect(page.locator("#messages .message-row")).to_have_count(3)
        page.locator("#settingsButton").click()
        page.locator('[data-settings-tab="sources"]').click()
        checks = page.locator("[data-checks]")
        checks.locator("summary").click()
        expect(checks.locator("dd small")).to_have_text(["Замеров · 2", "Замеров · 2"])
        page.locator("[data-source-refresh]").click()
        expect(checks).to_have_attribute("open", "")
        assert not errors
        browser.close()
    client.close()
    engine.dispose()
