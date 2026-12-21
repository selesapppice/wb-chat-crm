import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx
import pytest

import adspower_bridge as bridge
from adspower_bridge import AdsPowerLocal, BridgeError, _connect, _pair


def test_adspower_reuses_active_local_profile_without_starting_it(monkeypatch):
    client = AdsPowerLocal("http://local.adspower.net:50325", "secret", headless=False)
    calls = []

    async def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {"data": {"status": "active", "ws": {"puppeteer": "ws://127.0.0.1:9222/devtools/browser/test"}}}

    monkeypatch.setattr(client, "_request", request)
    endpoint = asyncio.run(client.start("profile-a"))

    assert endpoint.startswith("ws://127.0.0.1:")
    assert calls == [("GET", "/api/v1/browser/active", {"params": {"user_id": "profile-a"}})]


def test_adspower_starts_only_requested_local_profile(monkeypatch):
    client = AdsPowerLocal("http://local.adspower.net:50325", "", headless=False)
    calls = []

    async def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if path.endswith("/active"):
            return {"data": {"status": "inactive"}}
        return {"data": {"ws": {"puppeteer": "ws://127.0.0.1:9333/devtools/browser/test"}}}

    monkeypatch.setattr(client, "_request", request)
    endpoint = asyncio.run(client.start("profile-b"))

    assert endpoint.startswith("ws://127.0.0.1:")
    assert calls[1] == (
        "POST",
        "/api/v2/browser-profile/start",
        {"json": {"profile_id": "profile-b", "last_opened_tabs": "0", "proxy_detection": "0", "headless": "0"}},
    )
    assert not hasattr(client, "stop")


def test_bridge_rejects_nonlocal_endpoints():
    with pytest.raises(BridgeError, match="adspower_local_url_required"):
        AdsPowerLocal("https://example.com:50325", "", headless=False)

    class Playwright:
        chromium = object()

    with pytest.raises(BridgeError, match="adspower_local_cdp_required"):
        asyncio.run(_connect(Playwright(), "ws://example.com:9222/devtools/browser/x"))


def test_pair_requires_manual_confirmation(monkeypatch):
    class Response:
        status_code = 200
        def json(self):
            return {"accounts": []}

    class Client:
        posts = []
        async def get(self, *_args, **_kwargs):
            return Response()
        async def post(self, *args, **kwargs):
            self.posts.append((args, kwargs))
            return Response()

    client = Client()
    monkeypatch.setattr("builtins.input", lambda _prompt: "нет")
    with pytest.raises(BridgeError, match="wb_supplier_pair_not_confirmed"):
        asyncio.run(_pair(client, "secret", "pobeda", "sid-p"))
    assert client.posts == []
    monkeypatch.setattr("builtins.input", lambda _prompt: "ПРИВЯЗАТЬ")
    asyncio.run(_pair(client, "secret", "pobeda", "sid-p"))
    assert client.posts[0][1]["json"] == {"account_id": "pobeda", "supplier_id": "sid-p", "confirm": True}


def test_registered_profile_requires_explicit_first_selection_and_correct_sid():
    sid = UUID(int=17)
    account = "wb_" + sid.hex
    row = {"account_id": account, "profile_id": "test-profile", "supplier_id": str(sid),
           "profile_version": 1, "entity_name": "ИП Пример", "paired": False}
    crm = SimpleNamespace(get=AsyncMock(return_value=httpx.Response(200, json={"profiles": [row]})))
    assert asyncio.run(bridge.registered_cabinets(crm, "test", "zhelezoglo")) == []
    crm.get.assert_not_called()
    assert asyncio.run(bridge.registered_cabinets(crm, "test", "all")) == []
    selected = asyncio.run(bridge.registered_cabinets(crm, "test", account))
    assert selected == [bridge.Cabinet(account, "test-profile", "ИП Пример", str(sid), 1)]
    row["paired"] = True
    crm.get.return_value = httpx.Response(200, json={"profiles": [row]})
    assert asyncio.run(bridge.registered_cabinets(crm, "test", "all")) == selected
    row["supplier_id"] = str(UUID(int=18))
    crm.get.return_value = httpx.Response(200, json={"profiles": [row]})
    with pytest.raises(BridgeError, match="crm_profile_invalid"):
        asyncio.run(bridge.registered_cabinets(crm, "test", account))


def test_registered_profile_preserves_existing_page_and_supplies_revision(monkeypatch):
    sid = UUID(int=17)
    account = "wb_" + sid.hex
    cabinet = bridge.Cabinet(account, "local", "ИП Пример", str(sid), 2)
    page = Mock(url=bridge.SELLER_HOME, close=AsyncMock())
    page.is_closed.return_value = False
    page.locator.return_value.inner_text = AsyncMock(return_value="ИП Пример")
    context = Mock(pages=[page], new_page=AsyncMock(), cookies=AsyncMock())
    browser = Mock(contexts=[context], close=AsyncMock())
    browser.is_connected.return_value = True
    ads = SimpleNamespace(endpoint=AsyncMock(return_value="local-endpoint"), start=AsyncMock())
    status = {"accounts": [{"account_id": account, "supplier_id": str(sid), "needs_profile_confirmation": True}]}
    crm = SimpleNamespace(get=AsyncMock(return_value=httpx.Response(200, json=status)),
                          post=AsyncMock(return_value=httpx.Response(200, json={"ok": True, "created": True})))
    capture = AsyncMock(return_value=AsyncMock())
    monkeypatch.setattr(bridge, "_connect", AsyncMock(return_value=browser))
    monkeypatch.setattr(bridge, "install_adspower_capture", capture)
    monkeypatch.setattr("builtins.input", lambda _: "ПРИВЯЗАТЬ")

    async def scenario():
        context.cookies.return_value = [{"name": "x-supplier-id", "value": str(UUID(int=18))}]
        with pytest.raises(BridgeError, match="wb_supplier_pair_mismatch"):
            await bridge.attach_one(None, ads, cabinet, crm, "test", False)
        crm.get.assert_not_called()
        context.cookies.return_value = [{"name": "x-supplier-id", "value": str(sid)}]
        with pytest.raises(BridgeError, match="crm_existing_binding_required"):
            await bridge.attach_one(None, ads, cabinet, crm, "test", False, active_only=True)
        capture.assert_not_awaited()
        crm.post.assert_not_awaited()
        attachment = await bridge.attach_one(None, ads, cabinet, crm, "test", False)
        await bridge.Heartbeat(crm, "test", attachment).send()
        ingest = capture.await_args.kwargs["ingest_callback"]
        assert await ingest({"source_key": "feedback_internal"}) == "accepted"
        await attachment.close()

    asyncio.run(scenario())
    ads.start.assert_not_awaited()
    context.new_page.assert_not_awaited()
    page.close.assert_not_awaited()
    posts = crm.post.await_args_list
    assert [call.args[0].split("/")[-1] for call in posts] == ["pair", "heartbeat", "ingest"]
    assert all(call.kwargs["json"]["profile_version"] == 2 for call in posts)
