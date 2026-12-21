"""Read-only audit of production UI, fully synthetic local transport and SQLite."""
import pytest
import json
import os
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import main, services
from app.config import Settings, get_settings
from app.database import Base
from app.models import Account, Chat, Message, User
from app.reporting import get_report_db
from app.user_auth import AUTH_COOKIE, hash_password
from app.workspace_modules import get_workspace_db


@pytest.mark.parametrize("late_error", [False, True])
def test_synthetic_operator_audit(tmp_path, monkeypatch, late_error):
    from playwright.sync_api import expect, sync_playwright, TimeoutError as PlaywrightTimeout
    origin = "http://127.0.0.1:8123"
    evidence = tmp_path / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.sqlite3'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    settings = Settings(_env_file=None, app_mode="demo", active_accounts="zhelezoglo,pobeda", database_url=str(engine.url))
    monkeypatch.setattr(get_settings(), "active_accounts", "zhelezoglo,pobeda")
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(main, "account_token", lambda *_: "")
    monkeypatch.setattr(services, "account_token", lambda *_: "")
    def database():
        with sessions() as db:
            yield db
    for dependency in (main.get_db, get_report_db, get_workspace_db):
        monkeypatch.setitem(main.app.dependency_overrides, dependency, database)
    salt, hashed = hash_password("synthetic-password")
    now = datetime(2026, 12, 8, 10)
    with sessions.begin() as db:
        db.add(User(login="audit", display_name="Синтетический оператор", role="employee", active=True,
                    password_salt=salt, password_hash=hashed))
        for account, label, base in (("zhelezoglo", "Тестовый Б. Б.", 10), ("pobeda", "Учебный В. В.", 20)):
            db.add(Account(id=account, name=f"ИП {label}", token_env="SYNTHETIC_NO_TOKEN", enabled=True))
            db.flush()
            for n in (1, 2):
                db.add(Chat(id=base+n, account_id=account, wb_chat_id=f"shared-{n}",
                            buyer_name=f"Тест {label.split()[0]} {n}", article=f"12345{base+n}",
                            product=f"Тестовый товар {base+n}", unread=1 if n == 2 else 0,
                            preview="Последнее сообщение", updated_at=now - timedelta(minutes=n), is_demo=True,
                            raw_json=json.dumps({"goodCard":{"rid":f"rid-{account}-{n}"}})))
                db.add(Message(account_id=account, chat_id=base+n, wb_event_id=f"{account}-{n}-old", sender="client",
                               text=f"Архивное {'янтарь' if n == 2 else 'обычное'} сообщение", occurred_at=now-timedelta(days=60)))
                db.add(Message(account_id=account, chat_id=base+n, wb_event_id=f"{account}-{n}-last", sender="client",
                               text="Последнее сообщение", occurred_at=now-timedelta(minutes=n)))
    client = TestClient(main.app, base_url=origin)
    held, requests, errors, unexpected, results = [], [], [], [], []
    control = {"hold_account": None, "fail_read": False, "fail_send": False, "fail_account": None}
    def intercept(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != "127.0.0.1:8123":
            unexpected.append(url.hostname)
            return route.abort()
        account = parse_qs(url.query).get("account_id", [None])[0]
        if req.method not in {"GET", "HEAD"}:
            body = json.loads(req.post_data or "{}") if req.post_data else None
            if url.path.startswith("/api/auth/"):
                body = {"redacted": True}
            requests.append({"method": req.method, "path": url.path, "body": body})
        if control["fail_read"] and url.path.endswith("/read"):
            return route.fulfill(status=503, content_type="application/json", body='{"detail":"Тестовая ошибка сохранения прочтения"}')
        if control["fail_send"] and req.method == "POST" and url.path.endswith("/messages"):
            return route.fulfill(status=502, content_type="application/json", body='{"detail":"Тестовая ошибка WB"}')
        if control["fail_account"] == account and url.path == "/api/chats":
            return route.fulfill(status=503, content_type="application/json", body='{"detail":"Тестовая сессия ИП недоступна"}')
        client.cookies.clear()
        response = client.request(req.method, url.path + "?" + url.query, headers=req.all_headers(),
                                  content=req.post_data_buffer, follow_redirects=False)
        headers = dict(response.headers)
        headers.pop("content-length", None)
        if url.path == "/api/auth/login" and response.status_code == 200:
            headers["set-cookie"] = next(value for value in response.headers.get_list("set-cookie")
                                         if value.startswith(AUTH_COOKIE + "="))
        payload = (route, response.status_code, headers, response.content)
        if control["hold_account"] == account and url.path == "/api/chats":
            held.append(payload)
            return
        route.fulfill(status=response.status_code, headers=headers, body=response.content)
    def release(error=False):
        control["hold_account"] = None
        while held:
            route, code, headers, content = held.pop(0)
            route.fulfill(status=503 if error else code, headers=headers, body='{"detail":"Late obsolete error"}' if error else content)
    def record(name, passed, details=None):
        results.append({"scenario": name, "passed": bool(passed), "details": details})
    def snapshot(page):
        return page.evaluate("""() => ({account:state.accountId,selected:state.activeChat?.account_id,
          selectedChat:state.activeChat?.id,list:state.chats.map(c=>[c.id,c.account_id]),
          counts:state.chatCounts,buyer:document.querySelector('#buyerName').textContent,
          drawer:!document.querySelector('#orderDrawer').classList.contains('hidden'),
          subtitle:document.querySelector('#orderSubtitle').textContent,
          all:document.querySelector('#filterCountAll').textContent,
          unread:document.querySelector('#filterCountUnread').textContent,
          toast:document.querySelector('#toast').textContent})""")
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
            context = browser.new_context(viewport={"width":1440, "height":900}, service_workers="block")
            context.route("**/*", intercept)
            page = context.new_page()
            page.set_default_timeout(7000)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(origin+"/login")
            page.locator("#login").fill("audit")
            page.locator("#password").fill("synthetic-password")
            page.locator("#authForm button").click()
            page.locator('[data-account-tab="zhelezoglo"]').click()
            expect(page.locator('[data-chat-id="12"]')).to_be_visible()
            record("initial_two_accounts", page.locator('[data-account-tab]').count() == 2, snapshot(page))
            page.locator('[data-filter="unread"]').click()
            expect(page.locator('[data-chat-id]')).to_have_count(1)
            record("unread_filter_before_open", page.locator('[data-chat-id="12"]').count() == 1 and page.locator('#filterCountUnread').inner_text() == "1", snapshot(page))
            page.locator('[data-chat-id="12"]').click()
            expect(page.locator('#filterCountUnread')).to_have_text("0")
            page.wait_for_timeout(100)
            record("unread_after_explicit_open", page.locator('[data-chat-id]').count() == 0, snapshot(page))
            page.screenshot(path=str(evidence/"00-unread-read-row.png"))
            page.locator('#orderButton').click()
            expect(page.locator('#orderSubtitle')).to_contain_text("Тестовый")
            page.screenshot(path=str(evidence/"01-shift-order-drawer.png"))
            record("order_drawer_from_correct_chat", "Тестовый" in page.locator('#orderSubtitle').inner_text(), snapshot(page))
            page.locator('[data-close="orderDrawer"]').first.click()
            record("work_status_control_absent", page.get_by_role("button", name="В работе", exact=True).count() == 0, {"filters":page.locator('.filters').inner_text()})
            page.wait_for_timeout(2600)
            record("unread_after_poll", page.locator('[data-chat-id]').count() == 0, snapshot(page))
            page.screenshot(path=str(evidence/"00b-unread-after-poll.png"))
            page.reload()
            expect(page.locator('#chatList .list-empty')).to_be_visible()
            record("unread_filter_after_f5", page.locator('[data-chat-id]').count() == 0 and page.locator('#filterCountUnread').inner_text() == "0", snapshot(page))
            page.locator('[data-filter="all"]').click()
            for query, wanted in (("1234512",12),("Тест Тестовый 2",12),("янтарь",12)):
                with page.expect_response(lambda response, query=query: urlsplit(response.url).path == "/api/chats" and parse_qs(urlsplit(response.url).query).get("q") == [query]):
                    page.locator('#searchInput').fill(query)
                expect(page.locator('[data-chat-id]')).to_have_count(1)
                expect(page.locator(f'[data-chat-id="{wanted}"]')).to_be_visible()
                record("search_"+query, True, snapshot(page))
            page.screenshot(path=str(evidence/"02-old-message-search.png"))
            page.locator('[data-account-tab="pobeda"]').click()
            expect(page.locator('[data-chat-id="22"]')).to_be_visible()
            record("search_scope_on_switch", page.locator('#searchInput').input_value() == "" and snapshot(page)["selected"] == "pobeda", snapshot(page))
            page.locator('[data-account-tab="zhelezoglo"]').click()
            expect(page.locator('#searchInput')).to_have_value("янтарь")
            page.locator('#searchInput').fill("")
            expect(page.locator('[data-chat-id]')).to_have_count(2)
            page.reload()
            expect(page.locator('[data-chat-id="12"]')).to_be_visible()
            record("unread_after_f5", page.locator('#filterCountUnread').inner_text() == "0", snapshot(page))
            # Add local incoming data while browser stays on another dialog; production refresh code polls it.
            with sessions.begin() as db:
                chat = db.get(Chat, 12)
                chat.unread = 1
                chat.preview = "Новое синтетическое входящее"
                chat.updated_at = now+timedelta(minutes=1)
                db.add(Message(account_id="zhelezoglo",chat_id=12,wb_event_id="fresh-inbound",sender="client",text=chat.preview,occurred_at=chat.updated_at))
            page.evaluate("loadChats({allowCache:false,refreshActive:true})")
            record("incoming_count", page.locator('#filterCountUnread').inner_text() == "1", snapshot(page))
            control["fail_read"] = True
            page.locator('[data-chat-id="12"]').click()
            page.wait_for_timeout(400)
            record("read_save_error_restores_unread", page.locator('#filterCountUnread').inner_text() == "1", snapshot(page))
            record("read_save_error_visible", "ошиб" in page.locator('#toast').inner_text().lower(), snapshot(page))
            page.screenshot(path=str(evidence/"03-read-save-error.png"))
            control["fail_read"] = False
            page.locator('[data-chat-id="12"]').click()
            expect(page.locator('#filterCountUnread')).to_have_text("0")
            # Cold target list: keep old cabinet's list visible while Pobeda response is held.
            page.evaluate("state.chatLists.clear()")
            control["hold_account"] = "pobeda"
            page.locator('[data-account-tab="pobeda"]').click()
            page.wait_for_timeout(100)
            during = snapshot(page)
            record("loading_switch_list_is_scoped", all(item[1] == "pobeda" for item in during["list"]), during)
            page.screenshot(path=str(evidence/"04-delayed-switch-list.png"))
            stale = page.locator('[data-chat-id="12"]')
            if stale.is_visible():
                try:
                    stale.click(timeout=500)
                    record("loading_switch_blocks_pointer", False)
                except PlaywrightTimeout:
                    record("loading_switch_blocks_pointer", True)
                stale.focus()
                stale.press("Enter")
                page.wait_for_timeout(100)
                mismatch = snapshot(page)
                record("cannot_open_previous_cabinet_during_switch", mismatch["selected"] in (None,"pobeda"), mismatch)
                page.screenshot(path=str(evidence/"05-delayed-switch-selected.png"))
                if page.locator('#messageInput').is_enabled():
                    page.locator('#messageInput').fill("Синтетический target после переключения")
                    page.locator('#sendButton').click()
                    page.wait_for_timeout(100)
                    sends = [item for item in requests if item["method"] == "POST" and item["path"].endswith('/messages')]
                    record("action_target_matches_selected_account", bool(sends) and sends[-1]["body"]["account_id"] == "pobeda", sends[-1:] or None)
            release()
            expect(page.locator('[data-chat-id="22"]')).to_be_visible()
            page.wait_for_timeout(100)
            record("late_target_response_settles_correctly", snapshot(page)["selected"] == "pobeda", snapshot(page))
            page.locator('#messageInput').fill("Проверка выбранного кабинета")
            page.locator('#sendButton').click()
            expect(page.locator('#messageInput')).to_have_value("")
            sends = [x for x in requests if x["path"].endswith('/messages')]
            assert sends[-1]["body"]["account_id"] == "pobeda"
            with sessions() as db:
                assert db.scalar(select(Message).where(Message.text == "Проверка выбранного кабинета")).account_id == "pobeda"
            # Repeat requested Z->P->Z while original Z response is held, then deliver it last.
            page.evaluate("state.chatLists.clear()")
            control["hold_account"] = "zhelezoglo"
            page.locator('[data-account-tab="zhelezoglo"]').click()
            page.wait_for_timeout(60)
            page.locator('[data-account-tab="pobeda"]').click()
            expect(page.locator('[data-chat-id="22"]')).to_be_visible()
            control["hold_account"] = None
            page.locator('[data-account-tab="zhelezoglo"]').click()
            expect(page.locator('[data-chat-id="12"]')).to_be_visible()
            release(error=late_error)
            page.wait_for_timeout(100)
            record("z_p_z_stale_response_ignored", snapshot(page)["account"] == "zhelezoglo" and snapshot(page)["selected"] == "zhelezoglo" and all(x[1]=="zhelezoglo" for x in snapshot(page)["list"]),snapshot(page))
            # Sending failure does not display success or erase a draft.
            control["fail_send"] = True
            page.locator('#messageInput').fill("Неудачная синтетическая отправка")
            page.locator('#sendButton').click()
            expect(page.locator('#toast')).to_have_text("Тестовая ошибка WB")
            record("send_error_preserves_draft", page.locator('#messageInput').input_value() == "Неудачная синтетическая отправка", snapshot(page))
            control["fail_send"] = False
            page.wait_for_timeout(3200)
            # Missing target cabinet does not prevent returning to healthy cabinet.
            page.evaluate("state.chatLists.clear()")
            control["fail_account"] = "pobeda"
            page.locator('[data-account-tab="pobeda"]').click()
            page.wait_for_timeout(150)
            record("cabinet_load_error_visible", "недоступна" in page.locator('#toast').inner_text(),snapshot(page))
            page.screenshot(path=str(evidence/"06-unavailable-cabinet.png"))
            record("cabinet_load_error_clears_foreign_list", not any(x[1]!="pobeda" for x in snapshot(page)["list"]),snapshot(page))
            if page.locator('[data-chat-id="12"]').is_visible():
                page.locator('[data-chat-id="12"]').click()
                page.wait_for_timeout(100)
                record("failed_cabinet_cannot_open_foreign_chat", snapshot(page)["selected"] in (None,"pobeda"),snapshot(page))
                page.screenshot(path=str(evidence/"07-error-foreign-chat.png"))
                page.locator('#messageInput').fill("Синтетическая отправка мышью после 503 Учебного")
                page.locator('#sendButton').click()
                page.wait_for_timeout(150)
                sends = [item for item in requests if item["method"] == "POST" and item["path"].endswith('/messages')]
                record("failed_switch_mouse_send_target_correct", sends[-1]["body"]["account_id"] == "pobeda", sends[-1:])
            page.locator('[data-account-tab="zhelezoglo"]').click()
            expect(page.locator('[data-chat-id="12"]')).to_be_visible()
            page.wait_for_function("state.accountId === 'zhelezoglo' && state.activeChat?.account_id === 'zhelezoglo'")
            record("healthy_account_after_other_failure", snapshot(page)["selected"] == "zhelezoglo",snapshot(page))
            context.close()
            browser.close()
    finally:
        with sessions() as db:
            saved_sends = [{"account":msg.account_id,"chat":msg.chat_id,"text":msg.text} for msg in db.scalars(select(Message).where(Message.sender == "seller"))]
        result = {"scope":"synthetic-only, production UI/routes, no WB", "checks":results,"requests":requests,
                  "saved_sends":saved_sends,"page_errors":errors,"external_requests_blocked":unexpected}
        (evidence/"results.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
        client.close()
        engine.dispose()
    assert not unexpected, unexpected
    assert not errors, errors

    critical = {"unread_after_explicit_open", "unread_after_poll", "read_save_error_visible", "loading_switch_list_is_scoped", "late_target_response_settles_correctly", "z_p_z_stale_response_ignored", "cabinet_load_error_clears_foreign_list", "cabinet_load_error_visible", "send_error_preserves_draft"}
    assert all(x["passed"] for x in results if x["scenario"] in critical)
