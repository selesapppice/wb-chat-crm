"""Cabinet registration and independent write guards across ordinary CRM routes."""

import base64
import json
import time
from uuid import UUID

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from starlette.requests import Request

from app import (
    activity_journal, negative_feedback, product_analytics, question_repository,
    report_filters, report_periods, reporting, return_decisions, services, staff_analytics, workspace_modules,
)
from app.account_registry import registered_account_id
from app.config import Settings
from app.database import Base
from app.models import Account, CabinetRegistration, Chat, InternalWbAccountBinding, ReturnSnapshot, ReviewSnapshot
from app.question_repository import QuestionSnapshot
from app.reply_templates import template_list
from app.user_auth import Principal
from app.access_control import PRESETS


SIDS = tuple(UUID(int=i) for i in range(1, 5))
FIRST, SECOND, DISABLED, UNREGISTERED = map(registered_account_id, SIDS)
PILOTS = {"zhelezoglo", "darashina"}
VISIBLE = PILOTS | {FIRST, SECOND}
MANAGER = Principal(1, "test", "Проверка", "manager", permissions=PRESETS["manager"], is_owner=True, owner_factor=True)


@pytest.fixture
def database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'registered.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        for index, key in enumerate(sorted(VISIBLE | {DISABLED, UNREGISTERED, "pobeda"})):
            db.add(Account(id=key, name=f"Кабинет {index}", token_env="TEST", enabled=key != DISABLED))
        db.flush()
        for sid in SIDS[:3]:
            db.add(CabinetRegistration(account_id=registered_account_id(sid), supplier_id=str(sid)))
        for key in db.scalars(select(Account.id)):
            db.add_all([Chat(account_id=key, wb_chat_id="same-chat"),
                        QuestionSnapshot(account_id=key, question_id="same", text=f"question-{key}"),
                        ReviewSnapshot(account_id=key, feedback_id="same", current_text=f"review-{key}"),
                        ReturnSnapshot(account_id=key, request_number="same-claim")])
        db.commit()
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def client(database, monkeypatch):
    app = FastAPI()
    settings = Settings(_env_file=None, active_accounts="zhelezoglo,darashina")
    for module in (workspace_modules, reporting, report_filters, report_periods,
                   staff_analytics, product_analytics, activity_journal):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    for module in (workspace_modules, reporting, report_periods, staff_analytics,
                   product_analytics, activity_journal, negative_feedback):
        app.include_router(module.router)

    def session():
        with Session(database) as db:
            yield db

    for dep in (workspace_modules.get_workspace_db, reporting.get_report_db,
                activity_journal.get_journal_db, negative_feedback.get_negative_db):
        app.dependency_overrides[dep] = session
    app.dependency_overrides[activity_journal.require_operations_access] = lambda: MANAGER
    with TestClient(app) as client:
        yield client


def test_registered_list_draft_and_analytics_scope(client, database):
    assert {row["id"] for row in client.get("/api/workspace/meta").json()["accounts"]} == VISIBLE
    for kind, plural in (("review", "reviews"), ("question", "questions")):
        path = f"/api/workspace/{plural}"
        assert {row["account_id"] for row in client.get(path).json()["items"]} == VISIBLE
        assert client.get(path, params={"account_id": FIRST}).json()["items"][0]["text"] == f"{kind}-{FIRST}"
        draft = f"/api/workspace/drafts/{kind}"
        assert client.put(f"{draft}/{FIRST}/same", json={"text": "Свой текст"}).status_code == 200
        assert client.get(f"{draft}/{SECOND}/same").json()["text"] == ""
        for key in (DISABLED, UNREGISTERED, "pobeda", "all"):
            assert client.put(f"{draft}/{key}/same", json={"text": "Текст"}).status_code == 404

    for path in ("/api/report-summary", "/api/report-period", "/api/workspace/analytics/staff",
                 "/api/analytics/products", "/api/operations/activity", "/api/reports"):
        assert client.get(path, params={"account_id": FIRST}).status_code == 200, path
        for key in (DISABLED, UNREGISTERED, "pobeda"):
            assert client.get(path, params={"account_id": key}).status_code == 404, path
    with Session(database) as db:
        for key in (FIRST, "pobeda"):  # These two pre-existing paths admitted all three enabled legacy IDs.
            assert template_list(db, key, MANAGER)["templates"] == []
            assert client.get("/api/negative-feedback/threshold", params={"account_id": key}).status_code == 200
        for key in (DISABLED, UNREGISTERED):
            with pytest.raises(HTTPException) as exc:
                template_list(db, key, MANAGER)
            assert exc.value.status_code == 404
            assert client.get("/api/negative-feedback/threshold", params={"account_id": key}).status_code == 404


def test_report_operations_are_bound_to_registered_active_chat(client, database):
    with Session(database) as db:
        chat_ids = dict(db.execute(select(Chat.account_id, Chat.id)).all())
    response = client.post(f"/api/chats/{chat_ids[FIRST]}/reports", json={"account_id": FIRST})
    assert response.status_code == 201
    report_id = response.json()["id"]
    url = f"/api/reports/{report_id}"
    for key in (SECOND, DISABLED, UNREGISTERED, "pobeda"):
        assert client.get(url, params={"account_id": key}).status_code == 404
        assert client.post(f"/api/chats/{chat_ids[FIRST]}/reports", json={"account_id": key}).status_code == 404
    for key in (DISABLED, UNREGISTERED, "pobeda"):
        assert client.post(f"/api/chats/{chat_ids[key]}/reports", json={"account_id": key}).status_code == 404

    fields = {"account_id": FIRST, "client_key": "test-key", "operation_date": "2026-01-02",
              "operation_type": "other_expense", "amount_kopecks": 2900, "purpose": "Доставка"}
    assert client.post(f"{url}/operations", json={**fields, "account_id": SECOND}).status_code == 404
    assert client.post(f"{url}/operations", json=fields).status_code == 201
    assert client.get("/api/report-summary", params={"account_id": FIRST}).json()["operation_amount_kopecks"] == 2900
    assert client.get("/api/report-summary", params={"account_id": SECOND}).json()["operation_amount_kopecks"] == 0
    with Session(database) as db:
        db.get(Account, FIRST).enabled = False
        db.commit()
    assert client.get(url, params={"account_id": FIRST}).status_code == 404
    assert client.patch(url, json={"account_id": FIRST, "comment": "Обновление"}).status_code == 404
    assert client.post(f"{url}/operations", json=fields).status_code == 404
    assert client.get("/api/report-summary").json()["operation_amount_kopecks"] == 0


def test_configured_legacy_report_reader_keeps_original_write_limits(client, database, monkeypatch):
    settings = Settings(_env_file=None, active_accounts="pobeda,zhelezoglo,darashina")
    for module in (reporting, report_filters):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    with Session(database) as db:
        chat = db.scalar(select(Chat).where(Chat.account_id == "pobeda"))
        chat_id = chat.id
        report = reporting.ManagerReport(account_id="pobeda", chat_id=chat.id)
        db.add(report)
        db.commit()
        report_id = report.id
    records = client.get("/api/reports", params={"account_id": "pobeda"}).json()["reports"]
    assert [(row["id"], row["can_edit"]) for row in records] == [(report_id, False)]
    assert client.get(f"/api/reports/{report_id}", params={"account_id": "pobeda"}).json()["can_edit"] is False
    assert client.patch(f"/api/reports/{report_id}", json={"account_id": "pobeda", "comment": "Текст"}).status_code == 404
    assert client.post(f"/api/chats/{chat_id}/reports", json={"account_id": "pobeda"}).status_code == 404
    assert client.get("/api/workspace/questions", params={"account_id": "pobeda"}).status_code == 404


def _token(sid):
    payload = {"sid": str(sid), "exp": int(time.time()) + 3600, "acc": 3, "s": (1 << 7) | (1 << 11)}
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"test.{encoded}.fixture"


def test_registration_alone_cannot_authorize_reply_or_return(database, monkeypatch):
    from app.models import CabinetWritePermission

    # Independent quota approval does not grant registration or write access.
    monkeypatch.setattr("app.product_report_access.cached_case_seller", lambda *_: True)
    settings = Settings(_env_file=None, app_mode="live", public_origin="https://crm-fixture.invalid",
                        allow_question_answers=True, allow_return_actions=True)
    request = Request({"type": "http"})
    request.state.auth_user = MANAGER
    monkeypatch.setattr(workspace_modules, "get_settings", lambda: settings)
    token = _token(SIDS[0])
    monkeypatch.setattr(workspace_modules, "account_token", lambda *_: token)
    monkeypatch.setattr(services, "account_token", lambda *_: token)
    with Session(database) as db:
        def reply(key):
            return workspace_modules._reply_access(db, key, "question", request)

        def claim(key):
            return return_decisions._write_token(db, settings, key, MANAGER)

        def blocked(key, code):
            for guard in (reply, claim):
                with pytest.raises(HTTPException) as exc:
                    guard(key)
                assert exc.value.status_code == code

        assert return_decisions.find_snapshot(db, settings, FIRST, "same-claim").account_id == FIRST
        blocked(FIRST, 403)
        # Even existing per-cabinet grants cannot waive registration, activation or browser pairing.
        for key in (FIRST, DISABLED, UNREGISTERED):
            db.add_all(CabinetWritePermission(account_id=key, kind=kind, enabled=True)
                       for kind in ("question", "return"))
        db.commit()
        blocked(FIRST, 403)
        binding = InternalWbAccountBinding(account_id=FIRST, supplier_id=str(SIDS[1]))
        db.add(binding)
        db.commit()
        blocked(FIRST, 403)
        binding.supplier_id = str(SIDS[0])
        db.commit()
        blocked(FIRST, 403)
        registration = db.get(CabinetRegistration, FIRST)
        registration.adspower_profile_id = "test-profile"
        registration.adspower_profile_version = registration.confirmed_profile_version = 1
        db.commit()
        assert reply(FIRST) == claim(FIRST) == token
        token = _token(SIDS[1])
        blocked(FIRST, 403)
        token = _token(SIDS[0])
        registration.adspower_profile_version = 2
        db.commit()
        blocked(FIRST, 403)
        for key in (DISABLED, UNREGISTERED):
            blocked(key, 404)
            with pytest.raises(HTTPException) as exc:
                return_decisions.find_snapshot(db, settings, key, "same-claim")
            assert exc.value.status_code == 404


def test_official_question_sync_only_opens_client_for_selected_registration(database, monkeypatch):
    calls = []

    class LocalPages:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def list_question_page(self, *, answered, **_):
            calls.append(answered)
            return [] if answered else [{"id": "local-page", "text": "Локальный вопрос"}]

    monkeypatch.setattr(question_repository, "WBCaseClient", lambda *_: LocalPages())
    settings = Settings(_env_file=None)
    with Session(database) as db:
        def sync(key):
            task = question_repository.sync_question_cache(db, settings, key, _token(SIDS[0]), force=True)
            with pytest.raises(StopIteration) as done:
                task.send(None)
            return done.value.value

        for key in (DISABLED, UNREGISTERED, "pobeda"):
            assert sync(key)["skipped"] is True
        assert not calls
        first_page = sync(FIRST)
        assert first_page["questions"] == 1 and first_page["partial"]
        assert calls == [False]
        assert sync(FIRST)["skipped"] == "quota"
        assert calls == [False]
        assert db.scalars(select(QuestionSnapshot.account_id).where(
            QuestionSnapshot.question_id == "local-page")).all() == [FIRST]
