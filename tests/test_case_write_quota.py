"""Use the real seller-info cache and quota routing with an in-process WB transport."""
import asyncio
import base64
from contextlib import closing
import json
import sqlite3
import time
from types import SimpleNamespace
from uuid import UUID

from fastapi import HTTPException
import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import product_report_access as proof, wb_rate_limits, workspace_modules
from app.case_services import sync_return_cache
from app.config import Settings
from app.database import Base
from app.models import Account, CabinetRegistration, CabinetWritePermission, InternalWbAccountBinding
from app.return_decisions import _write_token
from app.wb_case_client import WBCaseClient
from app.wb_client import WBAPIError


SID = "55555555-5555-4555-8555-555555555555"
REGISTERED = "wb_" + UUID(SID).hex


def synthetic_token(**changes):
    claims = {"sid": SID, "exp": 4102444800, "s": (1 << 7) | (1 << 11),
              "acc": 3, "for": "self", "t": False, **changes}
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"test.{encoded}.fixture"


def test_missing_seller_proof_and_unsupported_token_have_distinct_reasons():
    token = synthetic_token()
    assert "привязку кабинета" in proof.case_access_reason(token)
    assert token not in proof.case_access_reason(token)
    assert "персональный или сервисный" in proof.case_access_reason("unknown")


@pytest.fixture
def seller(tmp_path, monkeypatch):
    path = tmp_path / "synthetic seller.db"
    settings = Settings(_env_file=None, app_mode="live", database_url=f"sqlite:///{path.as_posix()}",
                        active_accounts="zhelezoglo", public_origin="https://crm.example.test",
                        allow_review_answers=True, allow_question_answers=True, allow_return_actions=True)
    engine = create_engine(settings.database_url)
    Base.metadata.create_all(engine)
    wb_rate_limits.configure_wb_quota(str(path) + ".wb-limits")
    requests = []
    response = {"sid": SID}

    def handle(request):
        requests.append((request.method, str(request.url)))
        if str(request.url) == proof.SELLER_INFO:
            return httpx.Response(200, json=response)
        return httpx.Response(200, json={"data": {}, "claims": []})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    with Session(engine) as db:
        db.add(Account(id=REGISTERED, name="Synthetic", token_env="TEST"))
        db.flush()
        db.add(CabinetRegistration(account_id=REGISTERED, supplier_id=SID, adspower_profile_id="synthetic",
                                   adspower_profile_version=1, confirmed_profile_version=1))
        db.add(InternalWbAccountBinding(account_id=REGISTERED, supplier_id=SID))
        for kind in ("review", "question", "return"):
            db.add(CabinetWritePermission(account_id=REGISTERED, kind=kind, enabled=True))
        db.commit()
        yield db, settings, requests, response
    engine.dispose()


@pytest.mark.parametrize("kind", ["review", "question", "return"])
def test_cache_persists_exact_proof_and_only_enables_matching_routes(seller, monkeypatch, kind):
    db, settings, requests, _ = seller
    token = synthetic_token()
    principal = SimpleNamespace(can=lambda _: True)
    request = SimpleNamespace(state=SimpleNamespace(auth_user=principal))
    monkeypatch.setattr(workspace_modules, "get_settings", lambda: settings)
    monkeypatch.setattr(workspace_modules, "account_token", lambda *_: token)
    monkeypatch.setattr("app.services.account_token", lambda *_: token)

    def access():
        if kind == "return":
            return _write_token(db, settings, REGISTERED, principal)
        return workspace_modules._reply_access(db, REGISTERED, kind, request)

    client = WBCaseClient(token, proof.FEEDBACK_API, settings.wb_marketplace_api_base_url)
    with pytest.raises(HTTPException) as blocked:
        access()
    assert blocked.value.status_code == 409
    with pytest.raises(WBAPIError):
        client.verify_case_quota(REGISTERED, settings, kind)
    assert requests == []
    assert asyncio.run(proof.refresh_case_seller(db, settings, REGISTERED, token))
    assert asyncio.run(proof.refresh_case_seller(db, settings, REGISTERED, token))
    assert requests == [("GET", proof.SELLER_INFO)]
    assert access() == token
    assert wb_rate_limits.wb_quota_tier(token) == "unknown"
    assert not proof.cached_case_seller(REGISTERED, token + "rotated", settings, kind)
    assert not proof.cached_case_seller("zhelezoglo", token, settings, kind)

    slots = []

    async def record_slot(key, group, interval):
        assert key == token
        slots.append((group, interval))

    monkeypatch.setattr("app.wb_case_client.acquire_wb_slot", record_slot)

    async def exercise_routes():
        async with client:
            client.verify_case_quota(REGISTERED, settings, kind)
            if kind == "return":
                await client.get_return_claim("id", is_archive=False)
                await client.answer_return_claim("id", "approve1")
                await client.get_return_claim("id", is_archive=True)
                await client.get_feedback("id")
            elif kind == "review":
                await client.get_feedback("id")
                await client.answer_feedback("id", "Тест")
                await client.get_feedback("id")
                await client.get_question("id")
            else:
                await client.get_question("id")
                await client.answer_question("id", "Тест")
                await client.get_question("id")
                await client.get_feedback("id")

    asyncio.run(exercise_routes())
    allowed = ("returns", 3.05) if kind == "return" else ("feedbacks_questions", 0.40)
    assert slots == [allowed] * 3 + [("feedbacks_questions", 720.05)]
    with closing(sqlite3.connect(wb_rate_limits._quota_path)) as con, con:
        con.execute("UPDATE verified_report_access SET verified_at=?", (int(time.time()) - 86401,))
    assert not proof.cached_case_seller(REGISTERED, token, settings, kind)
    with pytest.raises(HTTPException) as expired:
        access()
    assert expired.value.status_code == 409


@pytest.mark.parametrize("bad_response", [{"sid": "unrelated"}, {"sid": SID, "error": True}, {}])
def test_unconfirmed_seller_info_never_grants_short_intervals(seller, bad_response):
    db, settings, requests, response = seller
    token = synthetic_token(**{"acc": 4, "for": "asid:test"})
    response.clear()
    response.update(bad_response)
    assert not asyncio.run(proof.refresh_case_seller(db, settings, REGISTERED, token))
    assert requests == [("GET", proof.SELLER_INFO)]
    assert not proof.cached_case_seller(REGISTERED, token, settings, "return")


def test_write_proof_is_not_refreshed_for_disabled_or_unpaired_cabinets(seller):
    db, settings, requests, _ = seller
    token = synthetic_token()
    settings.allow_review_answers = settings.allow_question_answers = settings.allow_return_actions = False
    assert not asyncio.run(proof.refresh_case_seller(db, settings, REGISTERED, token))
    settings.allow_return_actions = True
    permission = db.get(CabinetWritePermission, (REGISTERED, "return"))
    permission.enabled = False
    db.commit()
    assert not asyncio.run(proof.refresh_case_seller(db, settings, REGISTERED, token))
    permission.enabled = True
    db.get(CabinetRegistration, REGISTERED).confirmed_profile_version = 0
    db.commit()
    assert not asyncio.run(proof.refresh_case_seller(db, settings, REGISTERED, token))
    assert requests == []


def test_legacy_background_reads_share_verified_quota_and_respect_existing_pause(seller):
    db, settings, requests, response = seller
    legacy = "zhelezoglo"
    response["sid"] = "99999999-9999-4999-8999-999999999999"
    token = synthetic_token(**{"sid": response["sid"], "acc": 4, "for": "asid:test"})
    db.add(Account(id=legacy, name="Synthetic Legacy", token_env="LEGACY_TEST"))
    db.flush()
    db.add(InternalWbAccountBinding(account_id=legacy, supplier_id=response["sid"]))
    db.add(CabinetWritePermission(account_id=legacy, kind="return", enabled=True))
    db.commit()
    assert asyncio.run(proof.refresh_case_seller(db, settings, legacy, token))
    assert proof.cached_communication_seller(legacy, token, settings)
    assert not proof.cached_communication_seller("darashina", token, settings)
    start = time.time()
    result = asyncio.run(sync_return_cache(db, settings, legacy, token))
    assert result.get("partial") and "error" not in result
    assert requests == [("GET", proof.SELLER_INFO), ("GET", proof.RETURNS_API + "/api/v1/claims?is_archive=false&limit=200&offset=0")]
    with closing(sqlite3.connect(wb_rate_limits._quota_path)) as con:
        deadline, = con.execute("SELECT available_at FROM wb_slots WHERE group_name='returns'").fetchone()
    assert start + 3 <= deadline <= time.time() + 3.06
    wb_rate_limits.defer_wb_slot(token, "returns", 120)
    client = WBCaseClient(token, proof.FEEDBACK_API, settings.wb_marketplace_api_base_url)
    client.verify_case_quota(legacy, settings, "return")
    with pytest.raises(wb_rate_limits.WBQuotaWait) as wait:
        asyncio.run(client.get_return_claim("id", is_archive=False))
    assert wait.value.seconds > 60 and len(requests) == 2
