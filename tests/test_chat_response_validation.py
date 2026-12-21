"""Synthetic WB chat envelopes. HTTP requests are intercepted in memory."""

import asyncio

import httpx
import pytest

from uuid import uuid4
from read_cabinet_fixture import fixture_token_for
from app.wb_client import EventPage, WBAPIError, WBChatClient


@pytest.fixture(autouse=True)
def parser_quota(monkeypatch):
    # Response parsing only; quota enforcement has separate transport tests.
    async def reserved(*args, **kwargs):
        return None
    monkeypatch.setattr("app.wb_client.acquire_wb_slot", reserved)


def read(payload, *, events=True, status=200):
    def respond(request):
        assert request.method == "GET"
        assert request.url.path == "/api/v1/seller/" + ("events" if events else "chats")
        assert dict(request.url.params) == ({"next": "123"} if events else {})
        return httpx.Response(status, json=payload)

    async def run():
        client = WBChatClient(fixture_token_for(str(uuid4())), "https://example.invalid")
        async with httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(respond)) as fake:
            client._client = fake
            return await (client.get_events("123") if events else client.list_chats())

    return asyncio.run(run())


def test_supported_lists_and_explicit_empty_events():
    rows = [{"chat": {"chatID": "first"}, "eventID": "evt"}, {"chatId": 17}, {"chat_id": "last"}]
    assert read({"result": {"events": rows, "next": 456, "totalEvents": 3}}) == EventPage(rows, "456")
    assert read({"result": rows, "next": "456"}) == EventPage(rows, "456")
    assert read({"data": rows}) == EventPage(rows, None)
    assert read({"events": [], "next": 0}) == EventPage([], "0")
    for row in ({"events": []}, {"events": None}, {}):
        assert read({"result": {**row, "totalEvents": 0, "next": 789}}) == EventPage([], "789")
    chats = [{"chatID": "c1"}, {"id": "c2"}, {"chat_id": 23}]
    for body in (chats, {"result": chats}, {"chats": chats}, {"result": {"data": chats, "totalChats": 3}}):
        assert read(body, events=False) == chats
    assert read({"result": {"chats": []}}, events=False) == []


@pytest.mark.parametrize("events", [True, False])
def test_broken_rows_or_error_envelopes_cannot_be_successes(events):
    key = "events" if events else "chats"
    count = "totalEvents" if events else "totalChats"
    valid = {"chatID": "test"}
    for payload in (
        {}, {"result": None}, {"result": {}}, {"result": "bad"},
        {key: None}, {key: "bad"}, {key: [valid, None]}, {key: [valid, {}]},
        {key: [{"chatID": True}]}, {key: [{"chatID": "   "}]}, {key: [{"chatID": []}]},
        {key: [valid], count: 0}, {key: [valid], count: 2}, {key: [], count: False},
        {"result": {key: [], "error": True}}, {"result": {key: [], "success": False}},
        {"result": {key: []}, "ok": False}, {"result": {key: []}, "errors": ["private"]},
        {"error": "private", "result": {key: []}}, {"result": {key: [], "errors":["private"]}},
    ):
        with pytest.raises(WBAPIError) as err:
            read(payload, events=events)
        assert "private" not in str(err.value)
    with pytest.raises(WBAPIError):
        read({key: []}, events=events, status=302)


def test_event_positions_are_validated_before_exposing_any_rows():
    row = {"chatID": "ok"}
    for cursor in (True, False, -1, " ", "", "-3", 4.2, [], {}, "7" * 501, "１", "123x"):
        with pytest.raises(WBAPIError):
            read({"result": {"events": [row], "next": cursor}})
    for payload in (
        {"next": 45, "result": {"events": [row], "next": 46}},
        {"next": 46, "result": {"events": [{"chat": {"chatID": []}}]}},
        {"next": 46, "events": [row, {"eventID": "no-chat"}]},
        {"next": 46, "events": [row, {"chatID": "ok", "eventId": {}}]},
        {"next": 46, "result": {"totalEvents": 1}},
        {"next": 46, "totalEvents": 0, "events": {}},
    ):
        with pytest.raises(WBAPIError):
            read(payload)
