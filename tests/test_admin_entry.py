"""Exercise the real password gate on a disposable laptop-only database."""
import os
from pathlib import Path
import socket
import threading
import time
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import uvicorn

from app import main, owner_admin, services
from app.config import Settings
from app.database import Base
from app.models import Account


@pytest.fixture
def protected(tmp_path, monkeypatch):
    from app import access_control
    monkeypatch.setattr(access_control, "OWNER_SECOND_FACTOR_OPTIONAL", False)
    path = tmp_path / "pilot.db"
    url = f"sqlite:///{path.as_posix()}"
    engine = create_engine(url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    with sessions.begin() as db:
        db.add(Account(id="zhelezoglo", name="Тестовый · тест", token_env="TEST", enabled=True))
    settings = Settings(_env_file=None, database_url=url, app_mode="live", active_accounts="zhelezoglo",
                        backup_enabled=False, allow_send_messages=False, enable_internal_wb_capture=False)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(main, "SessionLocal", sessions)
    monkeypatch.setattr(services, "load_token", lambda *_: None)
    def database():
        with sessions() as session:
            yield session
    monkeypatch.setitem(main.app.dependency_overrides, main.get_db, database)
    monkeypatch.setitem(main.app.dependency_overrides, owner_admin.get_owner_db, database)
    main.prepare_first_access(path)
    keyfile = main.credential_path(path)
    initial = keyfile.read_text(encoding="utf-8-sig").split()[-1]
    main.prepare_first_access(path)
    assert initial == keyfile.read_text(encoding="utf-8-sig").split()[-1]
    try:
        yield keyfile, initial
    finally:
        engine.dispose()


def test_no_unauthenticated_first_user_or_private_endpoints(protected):
    keyfile, initial = protected
    client = TestClient(main.app, base_url="http://127.0.0.1:8812")
    for path in ("/", "/workspace", "/users", "/operations", "/docs"):
        assert client.get(path, follow_redirects=False).status_code == 303
    for path in ("/api/auth/users", "/api/accounts", "/api/auth/me", "/api/local-settings/api-tokens"):
        assert client.get(path).status_code == 401
    assert client.get("/api/internal-wb/status").status_code in (403, 404, 503)
    assert initial not in client.get("/login").text
    for tab in ("accounts", "security", "sources"):
        response = client.get("/?settings=" + tab)
        assert response.url.query == ("next=" + tab).encode()
        assert f'data-next="/?settings={tab}"' in response.text
    assert client.get("/?settings=invalid").url.query == b""
    setup = dict(login="admin", password="local-admin-password", display_name="Ирина")
    assert client.post("/api/auth/setup", json=setup).status_code == 401
    data = dict(login="admin", password=initial)
    assert client.post("/api/auth/login", json=data).json() == {"set_password": True}
    assert client.get("/api/accounts").status_code == 401
    assert client.post("/api/auth/setup", json={**setup, "first_password":initial, "password":initial}).status_code == 422
    invalid = client.post("/api/auth/setup", json={"first_password":initial, "password":"test"})
    assert invalid.status_code == 422 and initial not in invalid.text
    setup["first_password"] = initial
    assert client.post("/api/auth/setup", json=setup).status_code == 201
    assert not keyfile.exists()
    me = client.get("/api/auth/me").json()["user"]
    assert me["role"] == "manager" and me["is_owner"] is True and me["owner_factor"] is False
    blocked = client.get("/api/auth/users")
    assert blocked.status_code == 403 and blocked.json()["detail"] == "owner_second_factor_required"
    assert client.get("/api/auth/users", headers={"X-CRM-User": "42"}).status_code == 401
    assert client.post("/api/auth/setup", json=setup).status_code == 409
    assert client.post("/api/auth/logout").is_success
    assert client.post("/api/auth/login", json=data).status_code == 401
    assert client.post("/api/auth/login", json=dict(login="admin", password=setup["password"])).is_success


def test_team_browser(protected, monkeypatch, owner_step_ready):
    import base64
    from app import two_factor
    if os.name != "nt":
        # The target laptop exercises real Windows encryption.
        monkeypatch.setattr(two_factor, "protect", lambda uid, secret: secret[::-1])
        monkeypatch.setattr(two_factor, "unprotect", lambda uid, ciphertext: ciphertext[::-1])
    seconds = 1_880_000_000
    monkeypatch.setattr(two_factor, "now_seconds", lambda: seconds)
    pw = pytest.importorskip("playwright.sync_api")
    keyfile, initial = protected
    sock = socket.socket()
    sock.bind(("127.0.0.1",0))
    origin = "http://127.0.0.1:" + str(sock.getsockname()[1])
    server = uvicorn.Server(uvicorn.Config(main.app, lifespan="off", access_log=False, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets":[sock]}, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started: break
            time.sleep(.03)
        assert server.started
        with pw.sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path=os.environ.get("CRM_TEST_CHROMIUM_PATH") or None)
            def tab():
                page = browser.new_page(viewport={"width":1366,"height":768}, service_workers="block")
                page.route("**/*", lambda route: route.continue_() if urlsplit(route.request.url).netloc == urlsplit(origin).netloc else route.abort())
                page.set_default_timeout(5000)
                return page
            def snap(page, name):
                if os.getenv("WBCRM_PREVIEWS"):
                    page.screenshot(path=str(Path(os.environ["WBCRM_PREVIEWS"]) / (name + ".png")))
            def login(page, user, password):
                page.locator("#login").fill(user)
                page.locator("#password").fill(password)
                page.locator("#authForm button").click()
            page = tab()
            page.goto(origin + "/users")
            pw.expect(page.locator("h1")).to_have_text("Добро пожаловать")
            snap(page, "login")
            login(page, "admin", initial)
            page.locator("#displayName").fill("Ирина Петрова")
            page.locator("#password").fill("local-admin-password")
            page.locator("#confirm").fill("local-admin-password")
            page.locator("#authForm button").click()
            page.locator("#addUser").click()
            assert not keyfile.exists()
            page.locator("#displayName").fill("Мария Волкова")
            page.locator("#login").fill("maria")
            page.locator("#password").fill("local-employee-password")
            page.locator("#saveUser").click()
            row = page.locator("#usersList .user").filter(has_text="maria")
            pw.expect(row).to_be_visible()
            snap(page, "team")
            page.locator("#userSearch").fill("волк")
            pw.expect(page.locator("#usersList .user")).to_have_count(1)
            page.locator("#userSearch").clear()
            worker = tab()
            worker.goto(origin + "/")
            login(worker, "maria", "local-employee-password")
            pw.expect(worker.locator("#crmLogout")).to_be_visible()
            pw.expect(worker.locator("#teamNav")).to_have_count(0)
            worker.locator("#settingsButton").click()
            worker.locator('[data-settings-tab="security"]').click()
            pw.expect(worker.locator("#mfaSubmit")).to_have_text("Подключить")
            worker.locator("#mfaPassword").fill("local-employee-password")
            worker.locator("#mfaSubmit").click()
            worker.locator("#mfaSecret").wait_for(state="visible")
            key = base64.b32decode(worker.locator("#mfaSecret").text_content())
            worker.locator("#mfaCode").fill(two_factor._totp(key, seconds // 30))
            worker.locator("#mfaSubmit").click()
            worker.locator("#mfaDone").wait_for(state="visible")
            codes = worker.locator("#mfaRecoveryCodes").text_content().splitlines()
            assert len(codes) == 8
            worker.locator("#mfaDone").click()
            pw.expect(worker.locator("#mfaRecoveryCodes")).to_have_text("")
            pw.expect(worker.locator("#mfaSecret")).to_have_text("")
            pw.expect(worker.locator("#mfaSubmit")).to_have_text("Отключить защиту")
            worker.locator('[data-close="settingsModal"]').first.click()
            worker.locator("#crmLogout").click()
            worker.wait_for_url(origin + "/login")
            login(worker, "maria", "local-employee-password")
            worker.locator("#loginCode").fill(two_factor._totp(key, seconds // 30))
            worker.locator("#authForm button").click()
            pw.expect(worker.locator("#error")).to_contain_text("уже использован")
            seconds += 30
            worker.locator("#loginCode").fill(two_factor._totp(key, seconds // 30))
            worker.locator("#authForm button").click()
            worker.wait_for_url(origin + "/")
            worker.locator("#settingsButton").click()
            worker.locator('[data-settings-tab="security"]').click()
            worker.locator("#mfaPassword").fill("local-employee-password")
            worker.locator("#mfaCode").fill(codes[0])
            worker.locator("#mfaSubmit").click()
            pw.expect(worker.locator("#mfaStatus")).to_contain_text("Защита отключена")
            worker.locator('[data-close="settingsModal"]').first.click()
            assert worker.request.get(origin + "/api/auth/users").status == 403
            assert worker.request.patch(origin + "/api/auth/users/1", data={"active":False}).status == 403
            row.locator(".toggle-user").click()
            page.locator("#confirmAccess").click()
            pw.expect(row).to_contain_text("Отключён")
            assert worker.request.get(origin + "/api/accounts").status == 401
            worker.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            worker.wait_for_url(origin + "/login")
            row.locator(".toggle-user").click()
            page.locator("#confirmAccess").click()
            pw.expect(row).to_contain_text("Активен")
            row.locator(".edit-user").click()
            page.locator("#displayName").fill("Мария Петрова")
            page.locator("#role").select_option("developer")
            page.locator("#changePassword").click()
            page.locator("#password").fill("local-renewed-password")
            page.locator("#saveUser").click()
            pw.expect(row).to_contain_text("Технический пульт")
            pw.expect(row).to_contain_text("Мария Петрова")
            login(worker, "maria", "local-renewed-password")
            worker.wait_for_url(origin + "/operations")
            worker.locator("#openSecurity").click()
            pw.expect(worker.locator("#mfaSubmit")).to_have_text("Подключить")
            worker.locator("#closeSecurity").click()
            assert worker.request.get(origin + "/api/auth/users").status == 403
            page.goto(origin + "/")
            pw.expect(page.locator("#teamNav")).to_be_visible()
            page.locator("#teamNav").click()
            pw.expect(page.locator("#usersList .user")).to_have_count(2)
            page.set_viewport_size({"width":360,"height":740})
            assert page.evaluate("document.body.scrollWidth <= innerWidth")
            page.locator("#logout").click()
            page.wait_for_url(origin + "/login")
            assert page.request.get(origin + "/api/auth/users").status == 401
            browser.close()
    finally:
        server.should_exit = True
        thread.join(5)
        sock.close()
