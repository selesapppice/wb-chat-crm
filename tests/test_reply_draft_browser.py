"""Exercise both reply editors in two Chromium tabs against only a temporary CRM."""
import os
from urllib.parse import urlsplit
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import ai_settings, main, workspace_modules
from app.database import Base
from app.models import Account, AISetting, ReplyDraft, ReviewSnapshot, User, utcnow
from app.question_repository import QuestionSnapshot
from app.review_ai_import import ImportedReviewSuggestion, current_review_digest
from app.user_auth import hash_password


@pytest.mark.parametrize(("kind", "section", "agent"), [
    ("review", "reviews", "review_answers"), ("question", "questions", "question_answers"),
])
def test_late_receipts_and_other_tabs_preserve_employee_draft(tmp_path, monkeypatch, kind, section, agent):
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    origin = "http://127.0.0.1:8123"
    accounts = ("zhelezoglo", "darashina")
    engine = create_engine(f"sqlite:///{tmp_path / 'drafts.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    salt, hashed = hash_password("test-password")
    with sessions.begin() as db:
        db.add(User(id=1, login="worker", display_name="Сотрудник", role="employee",
                    password_salt=salt, password_hash=hashed, active=True))
        for account in accounts:
            db.add(Account(id=account, name=account, token_env="TEST", enabled=True))
            for source in ("one", "two"):
                db.add(ReviewSnapshot(account_id=account, feedback_id=source, current_text="Отзыв", rating=4))
                db.add(QuestionSnapshot(account_id=account, question_id=source, text="Вопрос"))
        for gate in ("global.all", f"global.{agent}", "account.zhelezoglo.all", f"account.zhelezoglo.{agent}"):
            db.add(AISetting(key=gate, enabled=True, actor_user_id=1))
        if kind == "review":
            db.flush()
            review = db.scalar(select(ReviewSnapshot).where(ReviewSnapshot.account_id == accounts[0],
                                                           ReviewSnapshot.feedback_id == "one"))
            db.add(ImportedReviewSuggestion(account_id=accounts[0], feedback_id="one", rec_id=7, log_id=1,
                    source_recorded_at=utcnow(), imported_at=utcnow(), review_digest=current_review_digest(db, review),
                    suggestion_id="a" * 64, text="Проверенное предложение", state="ready"))

    def database():
        with sessions() as db:
            yield db

    for dependency in (main.get_db, workspace_modules.get_workspace_db, ai_settings.get_ai_db):
        monkeypatch.setitem(main.app.dependency_overrides, dependency, database)
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(workspace_modules, "account_token", lambda *_: "")
    client = TestClient(main.app, base_url=origin)
    login = client.post("/api/auth/login", json={"login": "worker", "password": "test-password"})
    assert login.status_code == 200
    cookies = [{"name": name, "value": value, "url": origin} for name, value in client.cookies.items()]
    draft_path = f"/api/workspace/drafts/{kind}/zhelezoglo/one"
    ai_path = "/api/ai-work/draft"
    suggestion_path = "/api/workspace/reviews/zhelezoglo/one/ai-suggestion"
    second_path = draft_path.replace("/one", "/two")
    allowed_writes = {("PUT", draft_path), ("PUT", second_path),
                      ("PUT", draft_path.replace("zhelezoglo", "darashina")), ("POST", ai_path)}
    unexpected, errors, ai_calls, held = [], [], [], []
    delay = {"path": ""}

    def intercept(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != urlsplit(origin).netloc or (req.method != "GET" and (req.method, url.path) not in allowed_writes):
            unexpected.append((req.method, url.path))
            return route.abort()
        client.cookies.clear()
        resp = client.request(req.method, url.path + "?" + url.query, headers=req.all_headers(),
                              content=req.post_data_buffer, follow_redirects=False)
        headers = dict(resp.headers)
        headers.pop("content-length", None)
        if url.path == ai_path:
            ai_calls.append((req.post_data_json, resp.status_code, resp.json()))
        kwargs = dict(status=resp.status_code, headers=headers, body=resp.content)
        if url.path == delay["path"] and (req.method != "GET" or url.path == suggestion_path):
            held.append((route, kwargs))
            delay["path"] = ""
            return
        route.fulfill(**kwargs)

    def release():
        route, kwargs = held.pop()
        route.fulfill(**kwargs)

    def editor(page, account="zhelezoglo", source="one"):
        block = page.locator(f'[data-draft-editor][data-account-id="{account}"][data-source-id="{source}"]')
        expect(block).to_be_visible()
        if not block.evaluate("(el) => el.open"):
            block.locator("summary").click()
        return block

    def stored(account):
        with sessions() as db:
            return db.scalar(select(ReplyDraft.text).where(ReplyDraft.owner_key == "user:1", ReplyDraft.kind == kind,
                                                           ReplyDraft.source_id == "one", ReplyDraft.account_id == account))

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
            try:
                context = browser.new_context(service_workers="block")
                context.add_cookies(cookies)
                context.route("**/*", intercept)
                a, b = context.new_page(), context.new_page()
                for page in (a, b):
                    page.set_default_timeout(6000)
                    page.on("pageerror", lambda exc: errors.append(str(exc)))
                    page.goto(f"{origin}/workspace?section={section}&account_id=zhelezoglo")
                    editor(page)

                left, right = editor(a), editor(b)
                left.locator("textarea").fill("Текст до сохранения")
                right.locator("textarea").fill("Вторая вкладка")
                delay["path"] = draft_path
                left.locator("[data-save-draft]").click()
                expect(left.locator("[data-save-draft]")).to_be_disabled()
                left.locator("textarea").fill("Продолжил писать")
                a.locator('[data-account-tab="darashina"]').click()
                other = editor(a, "darashina")
                other.locator("textarea").fill("В другом кабинете")
                other.locator("[data-save-draft]").click()
                expect(other.locator("[data-draft-status]")).to_contain_text("Сохранён")
                release()
                expect(other.locator("textarea")).to_have_value("В другом кабинете")
                a.locator('[data-account-tab="zhelezoglo"]').click()
                left = editor(a)
                expect(left.locator("textarea")).to_have_value("Продолжил писать")
                expect(left.locator("[data-draft-status]")).to_contain_text("несохранённые")
                left.locator("[data-save-draft]").click()
                expect(left.locator("[data-draft-status]")).to_contain_text("Сохранён")
                right.locator("[data-save-draft]").click()
                expect(right.locator("[data-draft-conflict] pre")).to_have_text("Продолжил писать")
                expect(right.locator("textarea")).to_have_value("Вторая вкладка")
                expect(right.locator("[data-save-draft]")).to_be_disabled()
                assert stored("zhelezoglo") == "Продолжил писать"
                right.locator("[data-keep-draft]").click()
                right.locator("[data-save-draft]").click()
                expect(right.locator("[data-draft-status]")).to_contain_text("Сохранён")
                assert stored("zhelezoglo") == "Вторая вкладка"

                left.locator("textarea").fill("Ещё одна правка")
                left.locator("[data-save-draft]").click()
                expect(left.locator("[data-draft-conflict] pre")).to_have_text("Вторая вкладка")
                left.locator("[data-take-draft]").click()
                expect(left.locator("textarea")).to_have_value("Вторая вкладка")
                # Save a different card while the first one's receipt is in flight.
                left.locator("textarea").fill("Сохранение первой карточки")
                delay["path"] = draft_path
                left.locator("[data-save-draft]").click()
                a.locator(f'[data-open-{kind}="two"]').click()
                second = editor(a, source="two")
                second.locator("textarea").fill("Вторая карточка")
                second.locator("[data-save-draft]").click()
                expect(second.locator("[data-draft-status]")).to_contain_text("Сохранён")
                release()
                expect(second.locator("textarea")).to_have_value("Вторая карточка")
                a.locator(f"[data-{kind}-list]").click()
                left = editor(a)
                expect(left.locator("textarea")).to_have_value("Сохранение первой карточки")
                # A late AI-work response belongs to its original card and never writes an answer.
                delay["path"] = ai_path
                left.locator("[data-ai-draft]").click()
                left.locator("textarea").fill("После запроса AI")
                a.locator('[data-account-tab="darashina"]').click()
                other = editor(a, "darashina")
                release()
                expect(other.locator("[data-ai-draft-status]")).to_be_hidden()
                expect(other.locator("textarea")).to_have_value("В другом кабинете")
                other.locator("[data-ai-draft]").click()
                expect(other.locator("[data-ai-draft-status]")).to_contain_text("недоступен")
                a.locator('[data-account-tab="zhelezoglo"]').click()
                left = editor(a)
                expect(left.locator("textarea")).to_have_value("После запроса AI")
                left.locator("[data-ai-draft]").click()
                expect(left.locator("[data-ai-draft-status]")).to_have_text(ai_calls[0][2]["label"])
                expect(left.locator("textarea")).to_have_value("После запроса AI")
                assert stored("zhelezoglo") == "Сохранение первой карточки"
                assert stored("darashina") == "В другом кабинете"
                assert not ai_calls[0][2].get("text")
                assert [(data["account_id"], data["agent"], data["source_id"], code) for data, code, _ in ai_calls] == [
                    ("zhelezoglo", agent, "one", 200), ("darashina", agent, "one", 409), ("zhelezoglo", agent, "one", 200)]
                assert all(UUID(data["request_id"]).version == 4 for data, _, _ in ai_calls)
                if kind == "review":
                    load = left.locator("[data-load-suggestion]")
                    apply = left.locator("[data-apply-suggestion]")
                    status = left.locator("[data-suggestion-status]")
                    delay["path"] = suggestion_path
                    load.click()
                    left.locator("textarea").fill("Личная поправка")
                    release()
                    expect(status).to_contain_text("Черновик изменился")
                    expect(apply).to_be_hidden()
                    expect(left.locator("textarea")).to_have_value("Личная поправка")
                    load.click()
                    expect(apply).to_be_visible()
                    expect(left.locator("[data-suggestion-text]")).to_have_text("Проверенное предложение")
                    apply.click()
                    combined = "Личная поправка\n\nПроверенное предложение"
                    expect(left.locator("textarea")).to_have_value(combined)
                    assert stored("zhelezoglo") == "Сохранение первой карточки"
                    # A different tab saves after preview, before the explicit insertion.
                    load.click()
                    expect(apply).to_be_visible()
                    b.reload()
                    right = editor(b)
                    right.locator("textarea").fill("Сохранено в соседней вкладке")
                    right.locator("[data-save-draft]").click()
                    expect(right.locator("[data-draft-status]")).to_contain_text("Сохранён")
                    apply.click()
                    expect(status).to_contain_text("Черновик изменился")
                    expect(left.locator("textarea")).to_have_value(combined)
                    expect(left.locator("[data-draft-conflict] pre")).to_have_text("Сохранено в соседней вкладке")
                    assert stored("zhelezoglo") == "Сохранено в соседней вкладке"
                else:
                    expect(left.locator("[data-load-suggestion]")).to_have_count(0)
                assert not (unexpected or errors or held)
            finally:
                browser.close()
    finally:
        client.close()
        engine.dispose()
