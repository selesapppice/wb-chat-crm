import asyncio
import pytest
from app.wb_case_client import WBCaseClient
from app.wb_client import WBAPIError


def test_archive_uses_own_endpoint_without_invented_filters(monkeypatch):
    client=WBCaseClient("fake", "https://feedbacks-api.wildberries.ru", "unused")
    async def request(method,url,label,**kwargs):
        assert method == "GET" and url.endswith("/api/v1/feedbacks/archive")
        assert kwargs == {"retry":False,"params":{"take":100,"skip":200,"order":"dateDesc"}}
        return {"data":{"feedbacks":[{"id":"archived","text":"Old"}]},"error":False}
    monkeypatch.setattr(client,"_request",request)
    assert asyncio.run(client.list_archived_feedback_page(take=100,skip=200))[0]["id"] == "archived"


@pytest.mark.parametrize("take,skip", [(0,0),(5001,0),(True,0),(1,-1),(1,False)])
def test_invalid_bounds_never_send(take,skip,monkeypatch):
    client=WBCaseClient("fake","unused","unused")
    async def request(*args,**kwargs): pytest.fail("No network on invalid bounds")
    monkeypatch.setattr(client,"_request",request)
    with pytest.raises(ValueError): asyncio.run(client.list_archived_feedback_page(take=take,skip=skip))


@pytest.mark.parametrize("rows", [[{"id":"same"},{"id":"same"}], [{"id":""}], [{"id":"a"},{"id":"b"},{"id":"c"}]])
def test_invalid_page_is_not_accepted(rows,monkeypatch):
    client=WBCaseClient("fake","unused","unused")
    async def request(*args,**kwargs): return {"data":{"feedbacks":rows},"error":False}
    monkeypatch.setattr(client,"_request",request)
    with pytest.raises(WBAPIError): asyncio.run(client.list_archived_feedback_page(take=2,skip=0))


def test_oldest_first_archive_page_and_invalid_requests(monkeypatch):
    client = WBCaseClient("fake", "https://feedbacks-api.wildberries.ru", "unused")
    calls = []

    async def request(method, url, label, **kwargs):
        calls.append(kwargs["params"])
        return {"data": {"feedbacks": []}, "error": False}

    monkeypatch.setattr(client, "_request", request)
    asyncio.run(client.list_archived_feedback_page(take=500, skip=0, order="dateAsc"))
    with pytest.raises(ValueError):
        asyncio.run(client.list_archived_feedback_page(take=500, skip=199600))
    with pytest.raises(ValueError):
        asyncio.run(client.list_archived_feedback_page(take=500, skip=0, order="other"))
    assert calls == [{"take": 500, "skip": 0, "order": "dateAsc"}]
