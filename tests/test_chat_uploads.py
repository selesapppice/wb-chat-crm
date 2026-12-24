from email import policy
from email.parser import BytesParser
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main, wb_client, chat_uploads
from app.config import Settings
from app.database import Base
from app.models import Account, Chat, Message, ChatSendReceipt

PNG = ("фото.png", b"\x89PNG\r\n\x1a\ncontent", "image/png")
PDF = ("product.pdf", b"%PDF-1.6\ncontent\n%%EOF", "application/pdf")
JPEG = ("image.jpg", b"\xff\xd8\xff\xe0JPEG\xff\xd9", "image/jpeg")
URL = "/api/chats/1/messages"


@pytest.fixture
def chat(monkeypatch, sign_in_pilot):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    with sessions.begin() as db:
        db.add(Account(id="zhelezoglo", name="Магазин", token_env="WB_TOKEN_ZHELEZOGLO"))
        db.flush()
        db.add(Chat(id=1, wb_chat_id="buyer-chat", account_id="zhelezoglo", is_demo=False))

    def local_db():
        with sessions() as db:
            yield db

    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"result": {"chatID": "buyer-chat"}})

    async def open_client(self):
        self._client = httpx.AsyncClient(base_url="https://wb.invalid", transport=httpx.MockTransport(respond))
        return self

    async def reply(self, chat_id):
        assert chat_id == "buyer-chat"
        return "reply-test"

    async def slot(*args):
        pass

    monkeypatch.setattr(wb_client, "acquire_wb_slot", slot)
    monkeypatch.setattr(main.WBChatClient, "__aenter__", open_client)
    monkeypatch.setattr(main.WBChatClient, "refresh_reply_sign", reply)
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(main, "settings", Settings(_env_file=None, app_mode="live", allow_send_messages=True,
                                                  wb_token_zhelezoglo="fake"))
    monkeypatch.setitem(main.app.dependency_overrides, main.get_db, local_db)
    client = TestClient(main.app)
    sign_in_pilot(client, sessions)
    data = {"request_id": str(uuid4()), "account_id": "zhelezoglo", "wb_chat_id": "buyer-chat"}
    try:
        yield client, data, calls, sessions
    finally:
        client.close()
        engine.dispose()


@pytest.mark.parametrize("caption", ["", "Краткая инструкция"])
def test_wb_multipart_and_single_receipt(chat, caption):
    client, data, calls, sessions = chat
    data["text"] = caption
    files = [("file", f) for f in (PNG, PDF, JPEG)]
    first = client.post(URL, data=data, files=files)
    assert first.status_code == 200, first.text
    message = first.json()["message"]
    assert message["text"] == caption
    assert [f["name"] for f in message["sent_files"]] == [PNG[0], PDF[0], JPEG[0]]
    assert client.post(URL, data=data, files=files).json() == first.json()
    changed = ("file", (PNG[0], PNG[1] + b"2", PNG[2]))
    assert client.post(URL, data=data, files=[changed, *files[1:]]).status_code == 409
    assert len(calls) == 1
    request = calls[0]
    assert request.method == "POST" and request.url.path == "/api/v1/seller/message"
    envelope = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + request.content)
    fields, uploads = {}, []
    for part in envelope.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if name == "file":
            uploads.append((part.get_filename(), part.get_payload(decode=True), part.get_content_type()))
        else:
            fields[name] = part.get_payload(decode=True).decode()
    assert fields == {"replySign": "reply-test", **({"message": caption} if caption else {})}
    assert uploads == [PNG, PDF, JPEG]
    with sessions() as db:
        assert db.scalars(select(ChatSendReceipt)).one().status == "sent"
        assert "content" not in db.scalars(select(Message)).one().raw_json


def test_interrupted_upload_does_not_send_partial_message(chat):
    client, data, calls, _ = chat
    req = client.build_request("POST", URL, data=data, files=[("file", PNG), ("file", PDF)])
    truncated = req.read().split(PDF[1])[0]
    response = client.post(URL, content=truncated, headers={"content-type": req.headers["content-type"]})
    assert response.status_code == 422
    assert "прервалась" in response.json()["detail"]
    assert not calls


def test_rejected_uploads_do_not_consume_send_attempt(chat, monkeypatch):
    client, data, calls, sessions = chat
    for bad in [("bad.pdf", b"", PDF[2]), ("fake.png", PDF[1], PNG[2]), ("x.exe", JPEG[1], JPEG[2]),
                ("wrong.jpg", JPEG[1], PDF[2])]:
        assert client.post(URL, data=data, files={"file": bad}).status_code == 422
    assert client.post(URL, data={**data, "text": "a"*1001}, files={"file": PNG}).status_code == 422
    assert client.post(URL, data={**data, "account_id": "other"}, files={"file": PNG}).status_code == 409
    assert client.post(URL, json={**data, "text": "", "_files": ["fake"]}).status_code == 422
    monkeypatch.setattr(chat_uploads, "TOTAL_LIMIT", len(PNG[1]))
    assert client.post(URL, data=data, files=[("file", PNG)]*2).status_code == 413
    monkeypatch.setattr(chat_uploads, "FILE_LIMIT", 4)
    assert client.post(URL, data=data, files={"file": PNG}).status_code == 413
    monkeypatch.setattr(chat_uploads, "BODY_LIMIT", 10)
    assert client.post(URL, data=data, files={"file": PNG}).status_code == 413
    assert not calls
    with sessions() as db:
        assert not db.scalar(select(ChatSendReceipt))


def test_upload_requires_send_permission(chat, monkeypatch):
    client, data, calls, _ = chat
    monkeypatch.setattr(main.settings, "allow_send_messages", False)
    assert client.post(URL, data=data, files={"file": PDF}).status_code == 403
    assert not calls
