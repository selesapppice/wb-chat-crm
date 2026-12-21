import asyncio
from datetime import timezone
from unittest.mock import AsyncMock

import pytest
import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_module
from app.config import Settings
from app.database import Base
from app.main import enforce_message_send_policy
from app.models import Account, Chat
from app.services import _parse_datetime, _safe_error, _wb_timestamp
from app.wb_client import WBChatClient


def make_settings(**values) -> Settings:
    return Settings(_env_file=None, **values)


def test_live_mode_is_read_only_by_default():
    current = make_settings(app_mode="live")

    assert current.message_mode == "read_only"
    assert current.can_send_messages is False
    assert current.allow_return_actions is False


def test_demo_messages_remain_simulated():
    current = make_settings(app_mode="demo")

    assert current.message_mode == "simulated"
    assert current.can_send_messages is True


def test_chat_client_uses_official_chat_domain_by_default():
    current = make_settings()

    assert current.wb_chat_api_base_url == "https://buyer-chat-api.wildberries.ru"
    assert current.wb_feedbacks_api_base_url != current.wb_chat_api_base_url
    assert current.wb_returns_api_base_url != current.wb_chat_api_base_url


def test_add_timestamp_has_priority_over_removed_date_field():
    payload = {
        "addTimestamp": "2026-08-21T10:15:00Z",
        "date": "2024-01-01T00:00:00Z",
    }

    parsed = _parse_datetime(_wb_timestamp(payload, "date"))

    assert parsed.tzinfo == timezone.utc
    assert parsed.isoformat() == "2026-08-21T10:15:00+00:00"


def test_token_is_redacted_from_client_and_persisted_errors():
    token = "secret-token-value"
    client = WBChatClient(token, "https://buyer-chat-api.wildberries.ru")

    assert token not in client._safe_error_text(f"bad authorization {token}")
    assert token not in _safe_error(RuntimeError(f"bad authorization {token}"), token)


def test_server_rejects_real_send_while_safety_flag_is_off():
    with pytest.raises(HTTPException) as error:
        enforce_message_send_policy(simulated=False, allow_real_sends=False)

    assert error.value.status_code == 403


def test_demo_send_is_not_blocked_by_real_send_flag():
    enforce_message_send_policy(simulated=True, allow_real_sends=False)


def test_reply_sign_is_refreshed_as_opaque_string():
    client = WBChatClient("token", "https://buyer-chat-api.wildberries.ru")
    client.list_chats = AsyncMock(return_value=[
        {"chatID": "chat-1", "replySign": "opaque.value/with+symbols=="},
    ])

    result = asyncio.run(client.refresh_reply_sign("chat-1"))

    assert result == "opaque.value/with+symbols=="


def test_chat_client_retries_rate_limit_for_safe_get():
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "rate limit"})
        return httpx.Response(200, json={"result": {"chats": []}})

    async def run_request():
        client = WBChatClient("token", "https://buyer-chat-api.wildberries.ru")
        client._minimum_interval = 0
        async with httpx.AsyncClient(
            base_url="https://buyer-chat-api.wildberries.ru",
            transport=httpx.MockTransport(handler),
        ) as http_client:
            client._client = http_client
            return await client.list_chats()

    result = asyncio.run(run_request())

    assert result == []
    assert calls == 2


def test_live_message_endpoint_returns_403_before_wb_call(monkeypatch, sign_in_pilot):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    test_session = sessionmaker(bind=engine, expire_on_commit=False)
    with test_session() as session:
        account = Account(id="zhelezoglo", name="ИП Железогло М. В.", token_env="WB_TOKEN_ZHELEZOGLO")
        session.add(account)
        session.flush()
        chat = Chat(account_id=account.id, wb_chat_id="real-chat", buyer_name="Покупатель", is_demo=False)
        session.add(chat)
        session.commit()
        chat_id = chat.id

    def override_db():
        with test_session() as session:
            yield session

    main_module.app.dependency_overrides[main_module.get_db] = override_db
    monkeypatch.setattr(
        main_module,
        "settings",
        make_settings(
            app_mode="live",
            wb_token_zhelezoglo="dummy-token-that-must-not-be-called",
            allow_send_messages=False,
        ),
    )
    try:
        monkeypatch.setattr(main_module, "auth_session_factory", test_session)
        client = TestClient(main_module.app)
        sign_in_pilot(client, test_session)
        response = client.post(
            f"/api/chats/{chat_id}/messages",
            json={"text": "Это сообщение не должно уйти"},
        )
    finally:
        main_module.app.dependency_overrides.clear()

    assert response.status_code == 403
    assert "только на чтение" in response.json()["detail"]
