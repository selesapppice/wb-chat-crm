"""Both production screens, a synthetic cabinet and no AI/WB transport."""
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from workspace_browser_fixture import signed_in_request, workspace_page


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://ai-controls.test"
AGENTS = {"review_answers": "Ответы на отзывы", "question_answers": "Ответы на вопросы",
          "complaints": "Автоматические жалобы", "consultant": "Консультант сотрудника"}


def test_ai_workspaces_global_pause_policies_work_and_conflicts():
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    cabinets = [{"id": name, "name": label, "enabled": dict.fromkeys(["all", *AGENTS], True),
                 "effective_by_settings": dict.fromkeys(AGENTS, False), "operational": dict.fromkeys(AGENTS, False)}
                for name, label in (("zhelezoglo", "Первый"), ("darashina", "Второй"))]
    cab = cabinets[1]["id"]
    key = f"account.{cab}.review_answers"
    policy = {"global": {a: {"mode": "pause", "revision": 8, "effective_mode": "pause"} for a in AGENTS},
              "accounts": {c["id"]: {a: {"mode": None, "revision": 0, "effective_mode": "pause"}
                                     for a in AGENTS} for c in cabinets}}
    snapshot = {"agents": [{"id": a, "name": n} for a, n in AGENTS.items()],
                "global": {**dict.fromkeys(AGENTS, True), "all": False}, "connected": False,
                "editable": True, "signed_in": True, "accounts": cabinets, "revisions": {key: 6}, "unavailable_policy": policy,
                "history": [{"scope": "global", "agent": "question_answers", "event_type": "unavailable_policy",
                             "actor_name": "Сотрудник", "before_mode": None, "after_mode": "pause",
                             "changed_at": "2026-07-01T10:00:00"}]}
    item = {"id": 31, "agent": "question_answers", "source_id": "sample", "account_id": cab,
            "status": "needs_employee", "label": "Передано сотруднику", "created_at": "2026-07-01T10:00:00Z",
            "href": f"/workspace?section=questions&account_id={cab}&question_id=sample"}
    writes, errors, queue_reads = [], [], []
    env = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=select_autoescape(("html",)))
    request = signed_in_request()
    request["state"]["settings_view"] = True
    settings_page = env.get_template("index.html").render(
        local_state_scope="user-1", request=request, operation_types={},
        allowed=["chats", "questions", "reviews", "returns"], url_for=lambda _, path: "/static/" + path,
    )

    def serve(route):
        req, url = route.request, urlsplit(route.request.url)
        path, method = url.path, req.method
        if url.hostname != "ai-controls.test":
            errors.append(("external", method))
            return route.abort()
        if method == "PATCH" and path in ("/api/ai-settings", "/api/ai-settings/unavailable"):
            body = req.post_data_json
            writes.append((path, body))
            if path.endswith("/unavailable"):
                policy["accounts"][cab]["question_answers"].update(mode=body["mode"], effective_mode=body["mode"], revision=12)
            elif body["expected_revision"] == 6:
                # Another worker changed this key after the quick controls loaded.
                snapshot["revisions"][key] = 9
                return route.fulfill(status=409, json={"detail": "revision_conflict"})
            else:
                cabinets[1]["enabled"]["review_answers"] = body["enabled"]
                snapshot["revisions"][key] = 10
            return route.fulfill(json=snapshot)
        if method == "POST" and path == "/api/ai-work/31/resolve":
            writes.append((path, req.post_data_json))
            item.update(status="resolved", label="Обработано вручную")
            return route.fulfill(json=item)
        if method == "GET":
            if path == "/workspace":
                return route.fulfill(content_type="text/html; charset=utf-8", body=workspace_page(ROOT))
            if path == "/" and req.frame.parent_frame is not None and parse_qs(url.query) == {
                    "settings": ["ai"], "from_workspace": ["1"], "account_id": [cab]}:
                return route.fulfill(content_type="text/html; charset=utf-8", body=settings_page)
            if path.startswith("/static/"):
                return route.fulfill(path=ROOT / "app/static" / Path(path).name)
            if path == "/favicon.ico":
                return route.fulfill(status=204)
            if path == "/api/ai-settings":
                return route.fulfill(json=snapshot)
            if path == "/api/ai-work":
                q = parse_qs(url.query)
                queue_reads.append(q["state"][0])
                shown = q["account_id"] == [cab] and (q["state"] == ["resolved"]) == (item["status"] == "resolved")
                return route.fulfill(json={"items": [item] if shown else [], "total": int(shown), "pages": 1})
            if path in ("/api/accounts", "/api/workspace/meta"):
                return route.fulfill(json={"accounts": cabinets, "mode": "live", "sources": []})
            if path == "/api/developer/status":
                return route.fulfill(json={"unlocked": False})
            if path in {"/api/workspace/" + s for s in ("reviews","questions","returns","review-products","question-products")}:
                return route.fulfill(json={"items": [], "history": [], "available": True, "page": 1, "total": 0,
                                           "pages": 1,"status_options": []})
            if path.startswith("/api/reply-templates"):
                return route.fulfill(json={"items": []})
        errors.append((method, path))
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1240, "height": 850}, service_workers="block")
        page.set_default_timeout(5000)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", serve)
        page.goto(ORIGIN + "/workspace?section=reviews&account_id=" + cab)
        quick = page.locator("#quickAI")
        quick.locator("summary").click()
        expect(quick.get_by_role("heading")).to_have_text("Второй")
        expect(quick.locator("#quickAIStatus")).to_contain_text("Общая пауза")
        expect(quick.locator("#quickAIStatus")).to_contain_text("не подключён")
        expect(quick.locator("[data-quick-agent=question_answers]")).to_have_count(0)
        switch = quick.locator("[data-quick-agent=review_answers]")
        expect(switch).to_be_checked()
        switch.uncheck()
        expect(quick.locator("#quickAIStatus")).to_contain_text("другой сессии")
        expect(switch).to_be_checked()
        switch.uncheck()
        expect(quick.locator("#quickAIStatus")).to_contain_text("сохранена")
        expect(switch).not_to_be_checked()
        for rev, (_, body) in zip((6, 9), writes, strict=True):
            assert body == {"scope": "account", "agent": "review_answers", "account_id": cab,
                            "enabled": False, "expected_revision": rev}
        page.keyboard.press("Escape")
        expect(quick.locator("summary")).to_be_focused()
        page.locator("[data-section=returns]").click()
        expect(quick).to_be_hidden()
        page.locator("[data-section=questions]").click()
        quick.locator("summary").click()
        expect(quick.locator("[data-quick-agent=complaints]")).to_have_count(0)
        expect(quick.locator("[data-quick-agent=question_answers]")).to_be_checked()
        quick.get_by_role("link", name="Все настройки AI").click()

        full = page.frame_locator("#workspaceSettings.ready iframe").locator("#aiSettingsContent")
        expect(full.locator("#aiAccountSelect")).to_have_value(cab)
        expect(full.locator(".ai-connection")).to_contain_text("Общая пауза")
        expect(full.get_by_text("Передано сотруднику", exact=False)).to_be_visible()
        full.get_by_text("При недоступности AI", exact=True).click()
        expect(full.locator("[data-ai-policy]")).to_have_count(8)
        choice = full.get_by_role("combobox", name="Ответы на вопросы · Второй")
        expect(choice).to_have_value("")
        expect(full.get_by_text("По общему правилу · Приостановить").first).to_be_visible()
        choice.select_option("handoff")
        expect(choice).to_have_value("handoff")
        assert writes[-1] == ("/api/ai-settings/unavailable", {"scope": "account", "account_id": cab,
                              "agent": "question_answers", "mode": "handoff", "expected_revision": 0})
        work = full.locator("#aiLocalWork")
        expect(work.get_by_role("link")).to_have_attribute("href", item["href"])
        work.get_by_role("button", name="Обработано вручную").click()
        work.get_by_role("button", name="Закрыть задачу").click()
        expect(work).to_contain_text("Открытых обращений пока нет")
        work.get_by_role("combobox").select_option("resolved")
        expect(work.get_by_role("link")).to_be_visible()
        assert writes[-1] == ("/api/ai-work/31/resolve", {"account_id": cab})
        full.get_by_text("История изменений").click()
        expect(full.locator(".ai-history-row")).to_contain_text("Не задано → Приостановить")
        expect(full.locator(".ai-history-row")).to_contain_text("13:00")
        # A future confirmed connection and a viewer without write access have distinct states.
        snapshot.update(connected=True, editable=False, signed_in=False)
        snapshot["global"]["all"] = True
        cabinets[1]["effective_by_settings"]["question_answers"] = True
        cabinets[1]["operational"]["question_answers"] = True
        reads = len(queue_reads)
        page.reload()
        quick.locator("summary").click()
        quick.get_by_role("link", name="Все настройки AI").click()
        expect(full.locator(".ai-connection")).to_contain_text("Исполнитель AI подключён")
        expect(full.get_by_text("Разрешено · исполнитель подключён")).to_be_visible()
        expect(full.locator("[data-ai-toggle]").first).to_be_disabled()
        expect(full.locator("#aiLocalWork")).to_contain_text("Войдите в CRM")
        assert len(queue_reads) == reads
        browser.close()
    assert not errors, errors


def test_employee_uses_real_cabinet_policy_and_resolves_local_handoff(tmp_path, monkeypatch, owner_step_ready):
    pytest.importorskip("playwright")
    from fastapi.testclient import TestClient
    from playwright.sync_api import expect, sync_playwright
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app import main
    from app.ai_settings import get_ai_db
    from app.database import Base
    from app.models import Account, CrmOwner, User
    from app.question_repository import QuestionSnapshot
    from app.user_auth import AUTH_COOKIE, issue_session
    from app.workspace_modules import get_workspace_db

    account, agent = "darashina", "question_answers"
    engine = create_engine(f"sqlite:///{tmp_path/'controls.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory.begin() as db:
        db.add(Account(id=account, name="Кабинет Б", token_env="TEST_UNUSED"))
        owner = User(id=1, login="fixture-owner", display_name="Владелец", role="manager",
                     password_hash="unused", password_salt="unused")
        user = User(id=3, login="fixture-worker", display_name="Сотрудник", role="employee",
                    password_hash="unused", password_salt="unused")
        db.add_all([owner, user])
        db.flush()
        db.add(CrmOwner(singleton=1, user_id=1, claimed_via="first_setup"))
        owner_token = issue_session(db, owner)
        token = issue_session(db, user)
        db.add(QuestionSnapshot(account_id=account, question_id="Q-1", text="Тестовый вопрос"))
    def database():
        with factory() as db:
            yield db
    for dependency in (get_ai_db, get_workspace_db, main.get_db):
        monkeypatch.setitem(main.app.dependency_overrides, dependency, database)
    monkeypatch.setattr(main, "auth_session_factory", factory)
    client = TestClient(main.app)
    client.cookies.set(AUTH_COOKIE, token)
    admin = TestClient(main.app)
    admin.cookies.set(AUTH_COOKIE, owner_token)
    # Shared AI settings belong to the owner; the employee cannot change them.
    assert client.patch("/api/ai-settings", json={"scope": "global", "agent": "all", "enabled": True}).status_code == 403
    for flag in ["all", agent]:
        r = admin.patch("/api/ai-settings", json={"scope": "global", "agent": flag, "enabled": True})
        assert r.is_success, r.text
        r = admin.patch("/api/ai-settings", json={"scope": "account", "account_id": account,
                                                   "agent": flag, "enabled": True})
        assert r.is_success, r.text
    handoff = {"scope": "global", "agent": agent, "mode": "handoff", "expected_revision": 0}
    assert client.patch("/api/ai-settings/unavailable", json=handoff).status_code == 403
    assert admin.patch("/api/ai-settings/unavailable", json=handoff).is_success
    errors = []
    def local(route):
        req, url = route.request, urlsplit(route.request.url)
        if url.hostname != "testserver":
            errors.append(("external", url.hostname))
            return route.abort()
        if url.path.startswith("/static/") and req.method == "GET":
            return route.fulfill(path=ROOT / "app/static" / Path(url.path).name)
        if url.path == "/favicon.ico":
            return route.fulfill(status=204)
        if req.method != "GET" and not url.path.startswith(("/api/ai-settings", "/api/ai-work/")):
            errors.append((req.method, url.path))
            return route.abort()
        # Playwright routing strips Fetch Metadata. Reproduce it for the same-origin
        # settings frame only, as the browser does in test_settings_from_workspace.
        headers = {}
        if url.path == "/" and req.method == "GET" and req.is_navigation_request():
            parent = req.frame.parent_frame
            assert parent is not None and urlsplit(parent.url).netloc == url.netloc
            assert parse_qs(url.query) == {"settings": ["ai"], "from_workspace": ["1"], "account_id": [account]}
            headers = {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-origin"}
        r = client.request(req.method, url.path + "?" + url.query, headers=headers,
                           json=req.post_data_json if req.post_data else None)
        if not r.is_success:
            errors.append((r.status_code, url.path))
        route.fulfill(status=r.status_code, content_type=r.headers.get("content-type"), body=r.content)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(service_workers="block")
            page.set_default_timeout(5000)
            page.route("**/*", local)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://testserver/workspace?section=questions&account_id={account}")
            quick = page.locator("#quickAI")
            quick.locator("summary").click()
            for flag in ("all", agent):
                expect(quick.locator(f"[data-quick-agent={flag}]")).to_be_checked()
                expect(quick.locator(f"[data-quick-agent={flag}]")).to_be_disabled()
            expect(quick.locator("#quickAIStatus")).to_contain_text("Только просмотр")
            expect(quick).to_contain_text("Разрешено в настройках · нет подключения")
            quick.get_by_role("link").click()
            panel = page.frame_locator("#workspaceSettings.ready iframe").locator("#aiSettingsContent")
            expect(panel.locator("#aiAccountSelect")).to_have_value(account)
            expect(panel).to_contain_text("Общие настройки AI меняет только владелец CRM.")
            panel.get_by_text("При недоступности AI", exact=True).click()
            global_rule = panel.get_by_role("combobox", name="Ответы на вопросы · Все кабинеты")
            expect(global_rule).to_be_disabled()
            expect(panel.get_by_text("По общему правилу · Передать сотруднику")).to_be_visible()
            requested = client.post("/api/ai-work/draft", json={
                "account_id": account, "agent": agent, "source_id": "Q-1"})
            assert requested.status_code == 200, requested.text
            assert requested.json()["status"] == "needs_employee"
            work = panel.locator("#aiLocalWork")
            work.get_by_role("button", name="Обновить список").click()
            link = work.get_by_role("link")
            expect(link).to_have_attribute("href", requested.json()["href"])
            work.get_by_role("button", name="Обработано вручную").click()
            work.get_by_role("button", name="Закрыть задачу").click()
            expect(work).to_contain_text("Задача закрыта в CRM")
            work.get_by_role("combobox").select_option("resolved")
            expect(work).to_contain_text("Локальная задача закрыта сотрудником")
            expect(link).to_have_attribute("target", "_top")
            link.click()
            page.wait_for_url(lambda url: parse_qs(urlsplit(url).query).get("question_id") == ["Q-1"])
            expect(page.locator("#workspaceSettings[open]")).to_have_count(0)
            expect(page.locator("#content")).to_contain_text("Тестовый вопрос")
            browser.close()
        result = client.get("/api/ai-work", params={"account_id": account, "state": "resolved"}).json()
        assert result["total"] == 1 and result["items"][0]["resolved_by"] == 3
        assert not errors, errors
    finally:
        client.close()
        admin.close()
        engine.dispose()
