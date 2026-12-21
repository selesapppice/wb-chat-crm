"""Customer attachments are selected from local records, with offline WB responses."""
import asyncio
import base64
import json
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main, media_delivery as delivery
from app.config import Settings
from app.customer_media import gallery, message_attachments, public_media_url
from app.database import Base
from app.models import Account, Chat, InternalWbAccountBinding, Message, ReturnSnapshot, ReviewSnapshot
from app.review_details import review_details


ACCOUNT = "zhelezoglo"
SID = str(UUID(int=80))
FILE = str(UUID(int=90))
PHOTO = "https://mow-feedback-uuid-01-cdn-02.geobasket.ru/bucket/1.webp"
STREAM = "https://videofeedback01.wbbasket.ru/video/index.m3u8"
VIDEO = "https://claim-basket-10.wbbasket.ru/video/test.mp4"
IMAGE_BYTES = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"p" * 20
VIDEO_BYTES = b"\0\0\0\x18ftypisom" + b"v" * 10


def token(sid=SID, acc=3, exp=4102444800):
    subject = {3: "self", 4: "asid:synthetic"}.get(acc)
    data = json.dumps({"sid": sid, "exp": exp, "acc": acc, "t": acc == 2,
                       **({"for": subject} if subject else {})}).encode()
    return "local." + base64.urlsafe_b64encode(data).decode().rstrip("=") + ".test"


@pytest.fixture
def pilot(tmp_path, monkeypatch, sign_in_pilot):
    from app import wb_rate_limits
    monkeypatch.setattr(wb_rate_limits, "_memory", {})
    monkeypatch.setattr(wb_rate_limits, "_quota_path", None)
    url = f"sqlite:///{tmp_path / 'media.db'}"
    settings = Settings(_env_file=None, app_mode="live", active_accounts=ACCOUNT, database_url=url,
                        backup_enabled=False, media_cache_directory=str(tmp_path / "local"),
                        media_cache_reserve_mib=0, wb_token_zhelezoglo=token())
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as db:
        db.add(Account(id=ACCOUNT, name="Пилот", token_env="TEST"))
        db.add(InternalWbAccountBinding(account_id=ACCOUNT, supplier_id=SID))
        db.add(Chat(id=1, account_id=ACCOUNT, wb_chat_id="chat"))
        event = {"message": {"attachments": {"images": [{"url": "", "downloadID": FILE}, {"url": ""}],
                                              "files": [{"contentType": "application/pdf", "name": "Чек.pdf",
                                                         "downloadID": str(UUID(int=88))}]}}}
        db.add(Message(id=1, account_id=ACCOUNT, chat_id=1, sender="buyer", wb_event_id="local",
                       raw_json=json.dumps(event)))
        db.add(ReviewSnapshot(id=1, account_id=ACCOUNT, feedback_id="fb1", raw_json=json.dumps({
            "photoLinks": [{"fullSize": PHOTO}], "video": {"link": STREAM}})))
        db.add(ReturnSnapshot(id=1, account_id=ACCOUNT, request_number="claim",
                              raw_json=json.dumps({"videoPaths": [VIDEO]})))

    def database():
        with sessions() as db:
            yield db

    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setitem(main.app.dependency_overrides, main.get_db, database)
    from app.workspace_modules import get_workspace_db
    monkeypatch.setitem(main.app.dependency_overrides, get_workspace_db, database)
    service = delivery.MediaDelivery(delivery.build_cache(settings))
    monkeypatch.setattr(main.app.state, "media_delivery", service, raising=False)
    client = TestClient(main.app, base_url="http://127.0.0.1:8812")
    sign_in_pilot(client, sessions)
    calls = []

    async def read(url, credential=""):
        calls.append((url, credential))
        return VIDEO_BYTES if url == VIDEO else IMAGE_BYTES

    async def unverified(*args):
        return False

    monkeypatch.setattr(delivery, "verified_chat_seller", unverified)
    monkeypatch.setattr(delivery, "_read_file", read)
    try:
        yield sessions, settings, service, client, calls
    finally:
        client.close()
        engine.dispose()



def test_review_product_cover_in_list_detail_catalog_and_cache(pilot):
    from app.models import ProductSnapshot
    from app.product_result_sync import cover_batches
    sessions, settings, service, client, calls = pilot
    url = "https://basket-53.wbbasket.ru/vol19490/part1949002/1949002759/images/big/1.webp"
    with sessions.begin() as db:
        db.get(ReviewSnapshot, 1).nm_id = "1949002759"
        db.add(ProductSnapshot(account_id=ACCOUNT, nm_id="1949002759",
                               card_json=json.dumps(dict(photo_url=url, nm_id=1949002759))))
    query = "?account_id=" + ACCOUNT
    review = client.get("/api/workspace/reviews" + query).json()["items"][0]
    detail = client.get("/api/workspace/reviews" + query + "&feedback_id=fb1").json()["items"][0]
    group = client.get("/api/workspace/review-products" + query).json()["items"][0]
    route = review["product_cover"]
    assert route.startswith(f"/api/media/{ACCOUNT}/review/1/")
    assert route == detail["product_cover"] == group["product_cover"]
    assert not calls and all(m["url"] != route for m in review["media_files"])
    key = route.rsplit("/", 1)[1]
    assert ("review",1,key) in next(cover_batches(sessions, ACCOUNT))
    with sessions() as db:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(service.serve(db, settings, ACCOUNT, "review", 1, key, cache_only=True))
        assert exc.value.status_code == 404 and not calls
    assert client.get(route).content == IMAGE_BYTES
    with sessions() as db:
        response = asyncio.run(service.serve(db, settings, ACCOUNT, "review", 1, key, cache_only=True))
        assert response.body == IMAGE_BYTES and response.headers["X-CRM-Media"] == "hit"
    with sessions.begin() as db:
        db.get(ReviewSnapshot, 1).nm_id = "1949002795"
    assert client.get(route).status_code == 404
    assert calls == [(url, "")]


def test_question_cover_reuses_wb_photo_only_for_matching_seller_and_article(pilot):
    from app.models import ProductSnapshot
    from app.question_repository import QuestionSnapshot
    from app.product_result_sync import cover_batches
    sessions, settings, service, client, calls = pilot
    url = "https://basket-53.wbbasket.ru/vol19490/part1949002/1949002759/images/big/1.webp"
    with sessions.begin() as db:
        db.add(QuestionSnapshot(id=3, account_id=ACCOUNT, nm_id="1949002759", question_id="q1"))
        db.add(ProductSnapshot(account_id=ACCOUNT, nm_id="1949002759",
                               card_json=json.dumps(dict(photo_url=url, nm_id=1949002759))))
    query = "?account_id=" + ACCOUNT
    question = client.get("/api/workspace/questions" + query).json()["items"][0]
    detail = client.get("/api/workspace/questions" + query + "&question_id=q1").json()["items"][0]
    group = client.get("/api/workspace/question-products" + query).json()["items"][0]
    path = question["product_cover"]
    assert path.startswith(f"/api/media/{ACCOUNT}/question/3/")
    assert detail["product_cover"] == group["product_cover"] == path
    key = path.rsplit("/", 1)[1]
    assert ("question", 3, key) in [entry for batch in cover_batches(sessions, ACCOUNT) for entry in batch]
    assert client.get(path.replace("/question/", "/review/")).status_code == 404
    assert not calls
    assert client.get(path).content == IMAGE_BYTES
    with sessions.begin() as db:
        db.get(ReviewSnapshot, 1).nm_id = "1949002759"
    review = client.get("/api/workspace/reviews" + query).json()["items"][0]
    assert review["product_cover"].endswith("/" + key)
    with sessions() as db:
        for kind, row_id in (("review", 1), ("question", 3)):
            cached = asyncio.run(service.serve(db, settings, ACCOUNT, kind, row_id, key, cache_only=True))
            assert cached.body == IMAGE_BYTES
    with sessions.begin() as db:
        db.get(QuestionSnapshot, 3).nm_id = "1949002795"
    assert client.get(path).status_code == 404
    assert calls == [(url, "")]


def test_return_cover_validated_independently_of_buyer_files(pilot):
    from app.models import ProductSnapshot
    from app.return_workspace import claim_items, product_cover
    sessions, settings, service, client, calls = pilot
    url = "https://basket-38.wbbasket.ru/vol8632/part863279/863279529/images/big/1.webp"
    with sessions.begin() as db:
        row = db.get(ReturnSnapshot, 1)
        row.raw_json = json.dumps({"nmID": 863279529, "videoPaths": [VIDEO]})
        db.add(ProductSnapshot(account_id=ACCOUNT, nm_id="863279529",
                 card_json=json.dumps(dict(photo_url=url, nm_id=863279529))))
    with sessions() as db:
        item = claim_items(db, [db.get(ReturnSnapshot, 1)])[0]
        route = item["product_cover"]
        assert route.startswith(f"/api/media/{ACCOUNT}/return/1/")
        assert all(m["url"] != route for m in item["media_files"])
        key = route.rsplit("/", 1)[1]
        with pytest.raises(HTTPException) as exc:
            asyncio.run(service.serve(db, settings, ACCOUNT, "return", 1, key, cache_only=True))
        assert exc.value.status_code == 404 and not calls
        for bad in (url+"?x=3", url.replace("/1.webp", "/2.webp"), url.replace("863279529", "863279528"),
                    url.replace("basket-38.wbbasket.ru", "fake.invalid")):
            assert product_cover(db.get(ReturnSnapshot,1), "863279529", {"photo_url":bad}) is None
    assert client.get(route).content == IMAGE_BYTES
    with sessions() as db:
        response = asyncio.run(service.serve(db, settings, ACCOUNT, "return", 1, key, cache_only=True))
        assert response.body == IMAGE_BYTES and response.headers["X-CRM-Media"] == "hit"
    with sessions.begin() as db:
        db.get(ReturnSnapshot, 1).raw_json = '{"nmID":1234567}'
    assert client.get(route).status_code == 404
    assert calls == [(url, "")]


def test_download_requires_confirmed_seller(pilot):
    sessions, _, _, client, calls = pilot
    with sessions.begin() as db:
        route = main.message_payload(db.get(Message, 1))["media_files"][0]["url"]
        db.delete(db.query(InternalWbAccountBinding).filter_by(account_id=ACCOUNT).one())
    assert client.get(route).status_code == 403
    assert not calls


@pytest.mark.parametrize("invalid_token", [token(exp=1), token(str(UUID(int=81)))], ids=["expired", "mismatch"])
def test_nested_chat_files_survive_expired_access_but_require_visible_owner(pilot, invalid_token):
    sessions, settings, service, client, calls = pilot
    with sessions() as db:
        view = main.message_payload(db.get(Message, 1))
    image, missing, pdf = view["media_files"]
    assert FILE not in repr(view) and image["kind"] == "photo"
    assert missing["url"] is None and pdf["name"] == "Чек.pdf" and not calls
    route = image["url"]
    assert client.get(route, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get(route.replace(ACCOUNT, "unregistered")).status_code == 404
    assert client.get(route.replace("/chat/", "/review/")).status_code == 404
    assert not calls
    first = client.get(route)
    assert first.content == IMAGE_BYTES and first.headers["X-CRM-Media"] == "stored"
    assert calls == [(delivery.CHAT_DOWNLOAD + FILE, token())]
    settings.wb_token_zhelezoglo = invalid_token
    main.app.state.media_delivery = delivery.MediaDelivery(delivery.build_cache(settings))
    cached = client.get(route)
    assert cached.content == IMAGE_BYTES and cached.headers["X-CRM-Media"] == "hit"
    assert client.get(pdf["url"]).status_code == 403
    with sessions.begin() as db:
        db.get(Account, ACCOUNT).enabled = False
    assert client.get(route).status_code == 404 and len(calls) == 1
    with sessions.begin() as db:
        db.get(Account, ACCOUNT).enabled = True
        db.get(Message, 1).raw_json = "{}"
    assert client.get(route).status_code == 404


def test_review_and_return_use_saved_public_media_without_credentials(pilot):
    sessions, _, _, client, calls = pilot
    with sessions() as db:
        review = review_details(db, [db.get(ReviewSnapshot, 1)])[1]
        photo, hls = review["media_files"]
        claim = db.get(ReturnSnapshot, 1)
        route = gallery([], [VIDEO])[0].view(claim, "return")["url"]
    assert hls["stream"] and hls["original_url"] == STREAM and hls["url"] is None
    assert not calls
    assert client.get(photo["url"]).content == IMAGE_BYTES
    start = client.get(route, headers={"Range": "bytes=0-3"})
    assert start.status_code == 206 and start.content == VIDEO_BYTES[:4]
    assert start.headers["content-range"] == f"bytes 0-3/{len(VIDEO_BYTES)}"
    assert client.get(route, headers={"Range": "bytes=-8"}).content == VIDEO_BYTES[-8:]
    assert client.get(route, headers={"Range": "bytes=4-"}).content == VIDEO_BYTES[4:]
    assert client.get(route, headers={"Range": "bytes=65-"}).status_code == 416
    assert calls == [(PHOTO, ""), (VIDEO, "")]


@pytest.mark.parametrize("acc", [3, 4])
def test_verified_chat_attachments_use_seller_quota_for_entire_album(pilot, monkeypatch, acc):
    sessions, settings, service, _, calls = pilot
    settings.wb_token_zhelezoglo = token(acc=acc)
    slots = []

    async def verify(credential, key, config):
        assert key == "wb_" + UUID(SID).hex
        assert config is settings
        return credential == settings.wb_token_zhelezoglo

    async def reserve(credential, group, interval):
        slots.append((group, interval))

    monkeypatch.setattr(delivery, "verified_chat_seller", verify)
    monkeypatch.setattr(delivery, "acquire_wb_slot", reserve)
    with sessions.begin() as db:
        message = db.get(Message, 1)
        images = [{"downloadID": str(UUID(int=n))} for n in range(10, 19)]
        message.raw_json = json.dumps({"message":{"attachments":{"images":images}}})
    with sessions() as db:
        message = db.get(Message, 1)
        keys = [image.key(message, "chat") for image in message_attachments(message)]

        async def open_album():
            for _ in range(2):
                for key in keys:
                    response = await service.serve(db, settings, ACCOUNT, "chat", 1, key)
                    assert response.body == IMAGE_BYTES

        asyncio.run(open_album())
    assert slots == [("chat:download", 1.05)] * 9
    assert len(calls) == 9


def test_no_duplicate_download_and_paced_chat_reads(pilot):
    sessions, settings, service, client, calls = pilot
    settings.wb_token_zhelezoglo = token(acc=1)
    with sessions() as db:
        row = db.get(Message, 1)
        image, _, pdf = message_attachments(row)
        key = image.key(row, "chat")

        async def scenario():
            return await asyncio.gather(*(service.serve(db, settings, ACCOUNT, "chat", 1, key) for _ in range(4)))

        assert all(r.body == IMAGE_BYTES for r in asyncio.run(scenario()))
        response = client.get(pdf.view(row, "chat")["url"])
        assert response.status_code == 429 and int(response.headers["retry-after"]) > 300 and len(calls) == 1


@pytest.mark.parametrize(("acc", "delay", "verified", "expected"), [
    (1, 17, False, 360), (3, 125, False, 360), (4, 125, False, 360),
    (3, 125, True, 125), (4, 90, True, 90),
])
def test_official_download_reports_effective_retry_and_reuses_slot(pilot, monkeypatch, acc, delay, verified, expected):
    sessions, settings, service, _, _ = pilot
    settings.wb_token_zhelezoglo = token(acc=acc)
    calls = []

    async def verify(*args):
        return verified

    monkeypatch.setattr(delivery, "verified_chat_seller", verify)

    async def throttled(url, credential):
        calls.append(url)
        raise HTTPException(429, "Лимит WB", headers={"Retry-After": str(delay)})

    monkeypatch.setattr(delivery, "_read_file", throttled)
    with sessions() as db:
        for instance in (service, delivery.MediaDelivery(None)):
            with pytest.raises(HTTPException) as failed:
                asyncio.run(instance._chat_file(db, settings, ACCOUNT, FILE))
            assert failed.value.status_code == 429
            assert expected - 1 <= int(failed.value.headers["Retry-After"]) <= expected + 1
    assert calls == [delivery.CHAT_DOWNLOAD + FILE]


def test_test_token_cannot_request_chat_media(pilot):
    sessions, settings, service, _, calls = pilot
    settings.wb_token_zhelezoglo = token(acc=2)
    with sessions() as db, pytest.raises(HTTPException) as failed:
        asyncio.run(service._chat_file(db, settings, ACCOUNT, FILE))
    assert failed.value.status_code == 403 and not calls


@pytest.mark.parametrize(("credential", "url", "expected"), [
    (token(), delivery.CHAT_DOWNLOAD + FILE, "150"), ("", PHOTO, "60"),
])
def test_official_rate_header_applies_only_to_api_downloads(monkeypatch, credential, url, expected):
    transport = httpx.MockTransport(lambda req: httpx.Response(429, headers={"X-Ratelimit-Retry": "150"}))
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(transport=transport, **kwargs))
    with pytest.raises(HTTPException) as failed:
        asyncio.run(delivery._read_file(url, credential))
    assert failed.value.headers["Retry-After"] == expected


@pytest.mark.parametrize("bad", ["http://127.0.0.1/test", "https://localhost/file", PHOTO + "?token=private",
                                 PHOTO.replace(".ru/", ".ru.example/"), PHOTO.replace("https://", "https://user@"),
                                 "https://st.aestatic.net/chat-private/x", "file:///secret", "//localhost:8812/"])
def test_only_supported_public_media_origins(bad):
    assert public_media_url(bad) is None


@pytest.mark.parametrize(("status", "headers", "expected"), [
    (302, {"Location": "https://other.invalid/"}, 502), (202, {}, 409), (429, {"Retry-After": "19"}, 429),
    (200, {"Content-Length": str(delivery.MAX_FILE + 1)}, 413), (200, {"Content-Length": "123"}, 502)])
def test_wb_errors_never_become_cache_entries(monkeypatch, status, headers, expected):
    requests = []

    def handler(request):
        requests.append(request.url)
        return httpx.Response(status, headers=headers, content=b"bad")

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    url = delivery.CHAT_DOWNLOAD + FILE
    with pytest.raises(HTTPException) as exc:
        asyncio.run(delivery._read_file(url, token()))
    assert exc.value.status_code == expected and requests == [httpx.URL(url)]
    assert token() not in repr(exc.value)


def test_reject_html_and_uncacheable_pdf(pilot, monkeypatch):
    sessions, _, service, client, _ = pilot
    clock = [1000.0]
    monkeypatch.setattr("app.wb_rate_limits.time", SimpleNamespace(time=lambda: clock[0]))
    with sessions() as db:
        image, _, pdf = main.message_payload(db.get(Message, 1))["media_files"]

    async def invalid(url, credential):
        return b"%PDF-1.7" if url.endswith(str(UUID(int=88))) else b"<html>Login</html>"

    monkeypatch.setattr(delivery, "_read_file", invalid)
    assert client.get(image["url"]).status_code == 415
    clock[0] += 361
    response = client.get(pdf["url"])
    assert response.headers["X-CRM-Media"] == "bypass"
    assert response.headers["content-disposition"].startswith("attachment")
    assert not list(service.cache.directory.glob("*.bin"))
