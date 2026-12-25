from datetime import datetime, timezone
import sqlite3
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import main, source_status
from app.activity_journal import get_journal_db
from app.database import Base
from app.infrastructure import inspect_and_record
from app.models import Account, SyncState, UserAccessEvent
from app.reporting import get_report_db


@pytest.fixture
def local_app(tmp_path, monkeypatch, owner_step_ready):
    engine = create_engine(f"sqlite:///{tmp_path / 'operations.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    def database():
        with factory() as db:
            yield db
    with factory() as db:
        db.add(Account(id="zhelezoglo", name="ИП Тестовый",token_env="UNUSED"))
        db.add(SyncState(account_id="zhelezoglo",source="questions",status="error",
                         last_error="HTTP 401 unauthorized confidential-fixture",last_sync_at=datetime.now(timezone.utc)))
        db.commit()
    monkeypatch.setattr(main,"auth_session_factory",factory)
    monkeypatch.setattr(source_status, "official_credential", lambda *_: source_status.AccountCredential("available", "test-only"))
    for fn in (main.get_db,get_report_db,get_journal_db):
        monkeypatch.setitem(main.app.dependency_overrides,fn,database)
    client=TestClient(main.app,base_url="http://127.0.0.1:8123")
    yield client,factory
    client.close()
    engine.dispose()


def setup_principals(client):
    assert client.post("/api/auth/setup",json={"login":"lead","display_name":"Руководитель","password":"fixture-manager-pass"}).status_code==201
    for role in ("employee","developer"):
        assert client.post("/api/auth/users",json={"login":role,"display_name":role,"role":role,"password":"fixture-account-pass"}).status_code==201


def test_operations_routes_and_accounts_are_scoped(local_app):
    client, factory=local_app
    assert client.get("/operations",follow_redirects=False).headers["location"]=="/login?next=operations"
    setup_principals(client)
    assert client.get("/operations").status_code==200
    assert 'id="operationsNav"' in client.get("/").text
    assert client.post("/api/auth/logout").status_code==200
    for role in ("employee","developer"):
        assert client.post("/api/auth/login",json={"login":role,"password":"fixture-account-pass"}).status_code==200
        if role=="employee":
            denied_page = client.get("/operations", follow_redirects=False)
            assert denied_page.status_code == 303 and denied_page.headers["location"] == "/"
            assert client.get("/api/infrastructure/status").status_code==403
            assert 'id="operationsNav"' not in client.get("/").text
        else:
            assert client.get("/",follow_redirects=False).headers["location"]=="/operations"
            assert client.get("/api/infrastructure/status").status_code==200
            assert client.get("/api/auth/users").status_code==403
            assert client.get("/api/workspace/analytics/overview").status_code==403
            assert client.get("/api/chats").status_code==403
            assert client.patch("/api/ai-settings",json={}).status_code==403
        assert client.post("/api/auth/logout").status_code==200
    with factory() as db:
        actions=db.scalars(select(UserAccessEvent.action).order_by(UserAccessEvent.id)).all()
    assert actions==["setup","create","create","logout","login","logout","login","logout"]


def test_locked_database_keeps_workspaces_private_and_recovers(local_app, monkeypatch):
    client, factory = local_app
    setup_principals(client)
    url = factory.kw["bind"].url
    reader = create_engine(url, connect_args={"timeout": 0.01, "check_same_thread": False})
    monkeypatch.setattr(main, "auth_session_factory", sessionmaker(bind=reader))
    lock = sqlite3.connect(url.database)
    try:
        lock.execute("BEGIN EXCLUSIVE")
        status = client.get("/api/infrastructure/status")
        assert status.status_code == 503
        assert status.json()["code"] == "local_database_unavailable"
        assert "no-store" in status.headers["cache-control"]
        page = client.get("/operations")
        assert page.status_code == 503
        assert "Локальная база CRM сейчас недоступна" in page.text
        assert "Тестовый" not in page.text and "fixture" not in page.text
        lock.rollback()
        assert client.get("/operations").status_code == 200
        assert client.get("/api/infrastructure/status").json()["accounts"]
    finally:
        lock.close()
        reader.dispose()


def test_pult_opens_incident_and_filters_journal_in_browser(local_app):
    client, factory=local_app
    setup_principals(client)
    client.post("/api/auth/logout")
    client.post("/api/auth/login",json={"login":"developer","password":"fixture-account-pass"}).raise_for_status()
    inspect_and_record(factory,main.settings)
    # The technical panel uses the public cabinet label returned by the API.
    accounts = client.get("/api/infrastructure/status").json()["accounts"]
    label = next(a["name"] for a in accounts if a["id"] == "zhelezoglo")
    assert label.strip()
    origin=str(client.base_url).rstrip("/")
    errors=[]
    def route_local(route):
        url=urlsplit(route.request.url)
        assert url.netloc==urlsplit(origin).netloc and route.request.method=="GET"
        result=client.get(url.path+"?"+url.query,follow_redirects=False)
        route.fulfill(status=result.status_code,content_type=result.headers.get("content-type","text/plain"),body=result.content)
    with sync_playwright() as pw:
        import os
        browser=pw.chromium.launch(executable_path=os.environ.get("CRM_TEST_CHROMIUM_PATH") or None)
        try:
            page=browser.new_page(viewport={"width":390,"height":844})
            page.set_default_timeout(6000)
            page.on("pageerror",lambda e: errors.append(type(e).__name__))
            page.route("**/*",route_local)
            page.goto(origin+"/operations")
            expect(page.locator("#cabinets")).to_contain_text(label)
            expect(page.locator("#notifications")).to_contain_text("отклонил доступ")
            assert "confidential-fixture" not in page.locator("body").inner_text()
            page.get_by_role("link",name="Журнал действий").click()
            page.get_by_label("Раздел",exact=True).select_option("access")
            page.get_by_label("Кабинет",exact=True).select_option("global")
            expect(page.locator("#events")).to_contain_text("Создана учётная запись")
            expect(page.locator("#events a")).to_have_count(0)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not errors
        finally:
            browser.close()
