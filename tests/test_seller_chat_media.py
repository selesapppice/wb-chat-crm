import copy
import json

import pytest
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import Session

from app.customer_media import message_attachments
from app.database import Base
from app.models import Account, Chat, Message, InternalWbAccountBinding
from app.seller_chat_media import save_seller_chat_media, shard_chat_id

A = "zhelezoglo"
SID = "d4c11c55-619b-4acd-8a57-3cbef030fbdb"
CID = "750c573b-dc1e-4d86-b0b8-3a4ac7e14709"
EID = "0c896bee-cd61-49cb-8a0f-e3841744a89e"
FILE = "57d41707-bc04-41eb-992e-5e038bd4cd44"
STAMP = 1700000000000


def history():
    return {"events": [{"chatID": CID, "eventID": EID, "eventType": "message", "addTime": STAMP,
                        "sender": {"type": "client", "name": "Private name"}, "sign": "must-not-save",
                        "message": {"actionType": "create", "text": "Фото", "attachments": {
                            "images": [{"url": "", "imageUUID": FILE, "imageData": None, "date": "2023-11-14"}]}}}]}


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id=A, name="Pilot", token_env="TEST", enabled=True))
        db.add(InternalWbAccountBinding(account_id=A, supplier_id=SID))
        db.add(Chat(id=1, account_id=A, wb_chat_id="1:"+CID, unread=4, preview="Original"))
        db.flush()
        saved = {"chatID":"1:"+CID, "eventID":"1:"+EID, "sender":"client", "source":"android", "addTimestamp":STAMP,
                 "message":{"text":"Фото", "attachments":{"images":[{"url":"", "date":"2023-11-14"}]}}}
        db.add(Message(id=1, account_id=A, chat_id=1, wb_event_id="1:"+EID, sender="buyer", text="Фото",
                       raw_json=json.dumps(saved), delivery_status="received"))
        db.commit()
        yield db
    engine.dispose()


def save(db, data=None, sid=SID):
    return save_seller_chat_media(db, A, sid, "1:"+CID, data or history())


@pytest.mark.parametrize("platform", ["android", "ios", "rusite"])
def test_exact_history_recovers_media_idempotently_without_new_message_or_unread(db, platform):
    row = db.get(Message, 1)
    saved = json.loads(row.raw_json)
    saved["source"] = platform
    row.raw_json = json.dumps(saved)
    assert save(db)["recovered_attachments"] == 1
    db.commit()
    row = db.get(Message, 1)
    assert message_attachments(row)[0].download_id == FILE
    assert message_attachments(row)[0].view(row,"chat")["url"].startswith("/api/media/zhelezoglo/chat/1/")
    assert db.scalar(select(func.count()).select_from(Message)) == 1
    assert row.chat.unread == 4 and row.chat.preview == "Original" and row.text == "Фото"
    assert "must-not-save" not in row.raw_json and "Private name" not in row.raw_json
    assert save(db)["recovered_attachments"] == 0


@pytest.mark.parametrize("change", ["sender", "time", "text", "id", "uuid", "gallery", "action", "unknown_time"])
def test_unconfirmed_replays_do_not_attach_another_file(db, change):
    data=history();e=data["events"][0]
    if change=="sender": e["sender"]["type"]="seller"
    if change=="time": e["addTime"]+=1000
    if change=="text": e["message"]["text"]="Different"
    if change=="id": e["eventID"]=CID
    if change=="uuid": e["message"]["attachments"]["images"][0]["imageUUID"]="bad"
    if change=="gallery": e["message"]["attachments"]["images"]*=2
    if change=="action": e["message"]["actionType"]="edit"
    if change=="unknown_time":
        row=db.get(Message,1);saved=json.loads(row.raw_json);saved.pop("addTimestamp");row.raw_json=json.dumps(saved)
    assert save(db,data)["recovered_attachments"]==0
    assert message_attachments(db.get(Message,1))[0].download_id is None


def test_wrong_cabinet_or_chat_rejected_and_conflicting_replay_does_not_choose_first(db):
    with pytest.raises(ValueError,match="account_mismatch"): save(db,sid=CID)
    data=history();data["events"][0]["chatID"]=SID
    with pytest.raises(ValueError,match="scope_mismatch"):save(db,data)
    data=history();other=copy.deepcopy(data["events"][0]);other["message"]["attachments"]["images"][0]["imageUUID"]=SID
    data["events"].append(other)
    assert save(db,data)["recovered_attachments"]==0
    with pytest.raises(ValueError):shard_chat_id("2:"+CID)
