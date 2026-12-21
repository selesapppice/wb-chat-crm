"""Single-cabinet report handoff through local API sessions and synthetic receipts."""
import hashlib
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main, report_filters, reporting, services
from app.config import Settings
from app.database import Base
from app.models import Account, Chat, ChatSendReceipt, Message
from app.report_follow_up import open_report_follow_ups


ACCOUNT = "zhelezoglo"
SCOPE = {"account_id": ACCOUNT}


@pytest.fixture
def pilot(monkeypatch, tmp_path, owner_step_ready):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    with sessions.begin() as db:
        db.add(Account(id=ACCOUNT, name="Тестовый · тест", token_env="TEST", enabled=True))
        db.add_all(Chat(id=n, account_id=ACCOUNT, wb_chat_id=f"chat-{n}", is_demo=n == 3)
                   for n in (1, 2, 3))

    def database():
        with sessions() as db:
            yield db

    path = tmp_path / "reports.db"
    main.prepare_first_access(path)
    first_password = main.credential_path(path).read_text(encoding="utf-8-sig").split()[-1]
    settings = Settings(_env_file=None, database_url=f"sqlite:///{path.as_posix()}", active_accounts=ACCOUNT,
                        app_mode="live", allow_send_messages=False, backup_enabled=False)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "SessionLocal", sessions)
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(services, "load_token", lambda *_: None)
    for module in (reporting, report_filters):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    for dependency in (main.get_db, reporting.get_report_db):
        monkeypatch.setitem(main.app.dependency_overrides, dependency, database)
    clients = {login: TestClient(main.app, base_url="http://127.0.0.1:8812")
               for login in ("boss", "author", "first", "second")}
    users = {}
    try:
        for login, client in clients.items():
            credentials = {"login": login, "password": f"offline-password-{login}"}
            params = {**credentials, "display_name": f"Тест {login}"}
            if login == "boss":
                response = client.post("/api/auth/setup", json={**params, "login": "admin", "first_password": first_password})
                assert response.status_code == 201
                users[login] = response.json()["user"]["id"]
            else:
                response = clients["boss"].post("/api/auth/users", json={**params, "role": "employee"})
                assert response.status_code == 201
                users[login] = response.json()["id"]
                assert client.post("/api/auth/login", json=credentials).status_code == 200
        yield sessions, clients, users
    finally:
        for client in clients.values():
            client.close()
        engine.dispose()


def _reply(sessions, uid, *, chat=1, receipt_chat=None, receipt_actor=None,
           sender="seller", delivery="sent", receipt="sent", linked=True):
    # Never invoke a send route or a WB client. Model only the evidence left after a send.
    with sessions.begin() as db:
        message = Message(account_id=ACCOUNT, chat_id=chat, wb_event_id=f"local-{ACCOUNT}-{chat}-{uuid4()}",
                          sender=sender, text="Тестовое сообщение", actor_user_id=uid, delivery_status=delivery)
        db.add(message)
        db.flush()
        if receipt:
            db.add(ChatSendReceipt(account_id=ACCOUNT, wb_chat_id=f"chat-{receipt_chat or chat}",
                                   request_id=str(uuid4()), actor_user_id=receipt_actor or uid,
                                   text_sha256=hashlib.sha256(message.text.encode()).hexdigest(),
                                   message_id=message.id if linked else None, status=receipt))


def _check_access(client, rid, allowed, *, owner=False):
    history = client.get("/api/reports", params=SCOPE)
    if owner:
        assert history.status_code == 200
        assert next(row for row in history.json()["reports"] if row["id"] == rid)["can_edit"] is allowed
    else:
        assert history.status_code == 403
    if not allowed:
        for path in ("/api/chats/1", "/api/chats/1/case-card"):
            summary = client.get(path, params=SCOPE).json()["report_summary"]
            assert summary["id"] is None and summary["can_view"] is False
        assert not client.get("/api/chats/1/reports", params=SCOPE).json()["reports"]
        assert client.get(f"/api/reports/{rid}", params=SCOPE).status_code == 404
        assert client.post("/api/chats/1/reports", json=SCOPE).status_code == 404
        return
    for path in ("/api/chats/1", "/api/chats/1/case-card"):
        summary = client.get(path, params=SCOPE).json()["report_summary"]
        assert summary["id"] == rid and summary["can_edit"] is allowed
    reports = client.get("/api/chats/1/reports", params=SCOPE).json()["reports"]
    assert next(row for row in reports if row["id"] == rid)["can_edit"] is allowed
    assert client.get(f"/api/reports/{rid}", params=SCOPE).json()["can_edit"] is allowed
    existing = client.post("/api/chats/1/reports", json=SCOPE).json()
    assert existing["id"] == rid and existing["can_edit"] is allowed


def test_merge_distinct_fields_and_protect_concurrent_edits(pilot):
    _, clients, _ = pilot
    author, boss = clients["author"], clients["boss"]
    rid = author.post("/api/chats/1/reports", json=SCOPE).json()["id"]
    url = f"/api/reports/{rid}"
    def save(actor, expected, **changes):
        return actor.patch(url, json={**SCOPE, "expected": expected, **changes})
    assert save(boss, {"comment": ""}, comment="Исправил руководитель").status_code == 200
    assert save(author, {"nm_id": ""}, nm_id="123").status_code == 200
    clash = save(author, {"comment": "", "nm_id": "123"}, comment="Мой вариант", nm_id="234")
    assert clash.status_code == 409 and clash.json()["detail"]["fields"] == ["comment"]
    current = author.get(url, params=SCOPE).json()
    assert current["comment"] == "Исправил руководитель" and current["nm_id"] == "123"
    assert current["status"] == "draft"
    assert save(author, {"comment": ""}, comment=current["comment"]).status_code == 200
    assert save(author, {"comment": current["comment"]}, comment="Мой вариант").status_code == 200
    assert save(author, {"status": "draft"}, status="complete").json()["status"] == "complete"
    assert save(author, {}, comment="Подмена").status_code == 422


def test_report_tab_recovery_and_conflict_choices(pilot, monkeypatch):
    pw = pytest.importorskip("playwright.sync_api")
    from app import workspace_modules
    from app.negative_feedback import get_negative_db
    sessions, clients, _ = pilot
    author, boss = clients["author"], clients["boss"]
    rid = author.post("/api/chats/1/reports", json=SCOPE).json()["id"]
    url = f"/api/reports/{rid}"
    def database():
        with sessions() as db:
            yield db
    for dependency in (workspace_modules.get_workspace_db, get_negative_db):
        monkeypatch.setitem(main.app.dependency_overrides, dependency, database)
    monkeypatch.setattr(workspace_modules, "get_settings", lambda: main.settings)
    offline = False
    errors = []
    origin = "http://127.0.0.1:8812"
    def serve(route):
        request = route.request
        parts = urlsplit(request.url)
        if parts.netloc != urlsplit(origin).netloc or (request.method != "GET" and
                (request.method != "PATCH" or parts.path != url)):
            errors.append((request.method, parts.path))
            return route.abort()
        if offline and request.method == "PATCH":
            return route.fulfill(status=503, json={"detail": "Нет связи с CRM"})
        resp = author.request(request.method, parts.path + "?" + parts.query,
                              content=request.post_data, headers=request.headers)
        headers = {k: v for k, v in resp.headers.items() if k not in ("content-length", "content-encoding")}
        route.fulfill(status=resp.status_code, body=resp.content, headers=headers)
    def read():
        return author.get(url, params=SCOPE).json()
    with pw.sync_playwright() as driver:
        import os
        browser = driver.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        page = browser.new_page(viewport={"width": 1440, "height": 940}, service_workers="block")
        page.route("**/*", serve)
        page.set_default_timeout(6500)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(origin + "/?account_id=zhelezoglo&chat_id=1")
        pw.expect(page.locator("#chatReportStatus")).to_have_text("Отчёт требует заполнения")
        page.locator("#reportButton").click()
        field = page.locator('#reportForm [name="comment"]')
        pw.expect(field).to_be_visible()
        assert boss.patch(url, json={**SCOPE, "comment": "Первая правка"}).status_code == 200
        field.fill("Мой текст")
        pw.expect(page.locator("#reportConflictValues")).to_contain_text("Первая правка")
        assert read()["comment"] == "Первая правка"
        page.locator("#useSavedReport").click()
        pw.expect(field).to_have_value("Первая правка")
        pw.expect(page.locator("#reportSaveState")).to_contain_text("Черновик сохранён")
        assert boss.patch(url, json={**SCOPE, "comment": "Вторая правка"}).status_code == 200
        field.fill("Моя версия")
        pw.expect(page.locator("#reportConflictValues")).to_contain_text("Вторая правка")
        page.locator("#keepReportEdit").click()
        pw.expect(page.locator("#reportSaveState")).to_contain_text("Черновик сохранён")
        assert read()["comment"] == "Моя версия"
        offline = True
        field.fill("После перезагрузки")
        pw.expect(page.locator("#retryReportEdit")).to_be_visible()
        assert read()["comment"] == "Моя версия"
        offline = False
        page.reload()
        pw.expect(page.locator("#chatReportStatus")).to_have_text("Отчёт требует заполнения")
        pw.expect(page.locator("#reportForm")).to_be_visible()
        pw.expect(field).to_have_value("После перезагрузки")
        pw.expect(page.locator("#reportSaveState")).to_contain_text("Черновик сохранён")
        assert read()["comment"] == "После перезагрузки" and read()["status"] == "draft"
        page.locator("#completeReport").click()
        pw.expect(page.locator("#completeReport")).to_be_hidden()
        assert read()["status"] == "complete"
        assert not errors
        browser.close()


def test_confirmed_reply_grants_latest_employee_without_changing_author(pilot):
    sessions, clients, users = pilot
    author, first, second, boss = (clients[k] for k in ("author", "first", "second", "boss"))
    rid = author.post("/api/chats/1/reports", json=SCOPE).json()["id"]
    path = f"/api/reports/{rid}"
    assert author.patch(path, json={**SCOPE, "status": "complete"}).status_code == 200
    operation = author.post(path + "/operations", json={
        **SCOPE, "client_key": "test-approved-operation", "operation_date": "2026-12-07",
        "operation_type": "in_lk", "return_request_number": "test-claim", "amount_kopecks": 1000,
    })
    assert operation.status_code == 201
    op = f"{path}/operations/{operation.json()['id']}"
    with sessions.begin() as db:
        buyer = Message(account_id=ACCOUNT, chat_id=1, wb_event_id="new-buyer-event",
                        sender="buyer", text="Повторный вопрос")
        db.add(buyer)
        db.flush()
        open_report_follow_ups(db, ACCOUNT, {1: buyer})
        follow = {**SCOPE, "expected_message_id": buyer.id}
    assert author.get(path, params=SCOPE).json()["follow_up"]["pending"]
    _check_access(first, rid, False)
    assert first.patch(path, json={**SCOPE, "employee_name": "Тест first"}).status_code == 403
    assert first.post(path + "/follow-up/complete", json=follow).status_code == 403
    assert first.patch(op, json={**SCOPE, "amount_kopecks": 2000}).status_code == 403

    _reply(sessions, users["first"])
    _check_access(first, rid, True)
    _check_access(author, rid, True)
    _check_access(boss, rid, True, owner=True)
    assert first.patch(path, json={**SCOPE, "comment": "Первая правка"}).status_code == 200
    assert first.patch(op, json={**SCOPE, "amount_kopecks": 2000}).status_code == 200
    assert first.post(path + "/follow-up/complete", json=follow).status_code == 200

    _reply(sessions, users["second"])
    _check_access(first, rid, False)
    _check_access(second, rid, True)
    _check_access(author, rid, True)
    _check_access(boss, rid, True, owner=True)
    assert first.patch(path, json={**SCOPE, "comment": "Старая вкладка"}).status_code == 403
    assert first.patch(op, json={**SCOPE, "amount_kopecks": 9999}).status_code == 403
    assert first.post(op + "/void", json=SCOPE).status_code == 403
    assert first.post(path + "/follow-up/complete", json=follow).status_code == 403
    result = second.patch(path, json={**SCOPE, "comment": "Вторая правка"}).json()
    assert result["author_user_id"] == users["author"] and result["status"] == "complete"
    assert result["operations"][0]["amount_kopecks"] == 2000 and not result["follow_up"]["pending"]
    history = boss.get(path + "/history", params=SCOPE).json()["history"]
    for event in ("operation_edited", "report_follow_up_completed"):
        assert [row["actor_user_id"] for row in history if row["event"] == event] == [users["first"]]
    comments = {row["changes"]["comment"]["after"]: row["actor_user_id"] for row in history
                if row["event"] == "report_edited" and "comment" in row["changes"]}
    assert comments == {"Первая правка": users["first"], "Вторая правка": users["second"]}


def test_unconfirmed_or_mismatched_evidence_never_transfers_access(pilot, monkeypatch):
    sessions, clients, users = pilot
    author, first, second = (clients[k] for k in ("author", "first", "second"))
    rid = author.post("/api/chats/1/reports", json=SCOPE).json()["id"]
    _reply(sessions, users["first"])
    for params in ({"chat": 2}, {"receipt_chat": 2}, {"chat": 2, "receipt_chat": 1},
                   {"receipt": None}, {"receipt": "pending"}, {"receipt": "indeterminate"},
                   {"linked": False}, {"delivery": "simulated"}, {"delivery": "draft"},
                   {"sender": "buyer"}, {"receipt_actor": users["author"]}):
        _reply(sessions, users["second"], **params)
        assert second.patch(f"/api/reports/{rid}", json={**SCOPE, "comment": "Запрещено"}).status_code == 403, params
    _check_access(first, rid, True)
    _check_access(second, rid, False)
    assert author.post("/api/chats/3/reports", json=SCOPE).status_code == 404
    monkeypatch.setattr(main.settings, "app_mode", "demo")
    demo = author.post("/api/chats/3/reports", json=SCOPE).json()["id"]
    _reply(sessions, users["second"], chat=3)
    assert second.patch(f"/api/reports/{demo}", json={**SCOPE, "comment": "Демо"}).status_code == 403
