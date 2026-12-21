import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import activity_journal as journal
from app.database import Base
from app.models import (Account, AISettingChange, Chat, ChatSendReceipt, InfrastructureIncident, InternalWbObservation, ManagerReport, ManagerReportRevision,
                        Message, ReplyActionLog, ReturnActionLog, ReturnSnapshot, ReviewSnapshot, SyncLog, User, UserAccessEvent)
from app.user_auth import Principal
from app.access_control import PRESETS


AT = datetime(2026, 12, 4, 23, tzinfo=timezone.utc)
A, B = "zhelezoglo", "darashina"
SECRET = "private-customer-text-and-credentials"


@pytest.fixture
def api(two_synthetic_accounts):
    engine = create_engine("sqlite://", connect_args={"check_same_thread":False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([Account(id=x, name=x, token_env=SECRET) for x in (A,B)])
        db.add(User(id=4, login="private-login", display_name="private-person", role="manager", password_hash=SECRET,password_salt=SECRET))
        db.add_all([Chat(id=i, account_id=x, wb_chat_id=f"wb-{i}") for i,x in [(1,A),(2,B)]])
        db.add_all([Message(account_id=A,chat_id=1,sender="seller",wb_event_id="local-1",delivery_status="sent",
                            actor_user_id=4,text=SECRET,occurred_at=AT),
                    Message(account_id=A,chat_id=1,sender="buyer",wb_event_id="wb-in",delivery_status="received",text=SECRET),
                    Message(account_id=A,chat_id=1,sender="seller",wb_event_id="wb-out",delivery_status="sent",text=SECRET),
                    ReviewSnapshot(account_id=B,feedback_id="orphan",raw_json=SECRET),
                    ReviewSnapshot(account_id=A,feedback_id="R/9",raw_json=SECRET),
                    ReturnSnapshot(id=3,account_id=A,request_number="claim 3"),
                    ManagerReport(id=5,account_id=A,chat_id=1,employee_name=SECRET,comment=SECRET),
                    UserAccessEvent(actor_user_id=4,subject_user_id=4,action="role_change",occurred_at=AT)])
        for key in ("orphan","R/9"):
            db.add(ReplyActionLog(account_id=A,kind="review",source_id=key,actor_user_id=4,status="verified",
                                  text_sha256=SECRET,error=SECRET,updated_at=AT))
        db.add_all([ReturnActionLog(account_id=A,return_snapshot_id=3,request_number="claim 3",action="approve1",
                      status="accepted_unverified",comment=SECRET,error=SECRET,completed_at=AT,
                      response_json=json.dumps({"actor_user_id":4,"private":SECRET})),
                    ReturnActionLog(account_id=B,return_snapshot_id=3,request_number="claim 3",action=SECRET,
                      status=SECRET,response_json="{invalid",requested_at=AT),
                    ManagerReportRevision(report_id=5,account_id=A,event="report_edited",actor_user_id=4,
                                          actor_name=SECRET,changes_json=SECRET,created_at=AT),
                    ManagerReportRevision(report_id=5,account_id=B,event=SECRET,changes_json=SECRET,created_at=AT),
                    AISettingChange(key="global",scope="global",agent="consultant",before_enabled=False,after_enabled=True,
                                    actor_user_id=4,actor_name=SECRET,changed_at=AT+timedelta(seconds=5)),
                    InternalWbObservation(event_id=SECRET,event_hash="hash",account_id=A,supplier_id=SECRET,source_key=SECRET,
                                          host="seller.wildberries.ru",path=SECRET,method="GET",response_json=SECRET,observed_at=AT),
                    SyncLog(account_id=A,status="error",error=SECRET,finished_at=AT),
                    SyncLog(account_id=B,status="success",finished_at=AT+timedelta(seconds=2))])
        db.commit()
    app=FastAPI()
    app.state.test_engine=engine
    app.include_router(journal.router)

    @app.middleware("http")
    async def principal(request: Request, call_next):
        role = request.headers.get("x-test-role")
        if role:
            granted = request.headers.get("x-test-permissions")
            request.state.auth_user = Principal(4,"private-login","private-person",role,
                                                permissions=PRESETS[role] if granted is None else frozenset(granted.split(",")))
        return await call_next(request)

    def tmp_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[journal.get_journal_db]=tmp_session
    queries=[]
    event.listen(engine,"before_cursor_execute", lambda conn,cursor,stmt,params,ctx,many: queries.append(stmt))
    with TestClient(app) as client:
        yield client, queries
    engine.dispose()


def test_activity_privacy_authority_and_exact_links(api):
    client, queries = api
    url="/api/operations/activity"
    assert client.get(url).status_code in (401,403)
    assert client.get(url,headers={"x-test-role":"employee"}).status_code == 403
    # A manager account is not an owner: without the granted section it sees nothing here.
    assert client.get(url,headers={"x-test-role":"manager","x-test-permissions":"chats"}).status_code == 403
    manager=client.get(url,headers={"x-test-role":"manager"})
    assert manager.status_code == 200
    rows=manager.json()["items"]
    assert len(rows) == 12
    assert SECRET not in manager.text and "private-person" not in manager.text and "private-login" not in manager.text
    assert all(r["at"].endswith("Z") and r["action"] and r["module_label"] and r["result"] for r in rows)
    assert [r["module"] for r in rows[:2]] == ["ai_settings","sync"]
    assert len([r for r in rows if r["module"]=="chats"]) == 1
    replies=[r for r in rows if r["module"]=="reviews"]
    assert len(replies)==2 and sum(bool(r["href"]) for r in replies)==1
    target=next(r for r in replies if r["href"])
    assert parse_qs(urlsplit(target["href"]).query)=={"section":["reviews"],"account_id":[A],"feedback_id":["R/9"]}
    returns={r["account_id"]:r for r in rows if r["module"]=="returns"}
    assert returns[A]["actor_id"]==4 and returns[A]["href"] and returns[B]["actor_kind"]=="unknown" and not returns[B]["href"]
    assert all(r["href"] is None for r in rows if r["module"]=="reports" and r["account_id"]==B)
    tech=client.get(url,headers={"x-test-role":"developer"}).json()
    assert tech["total"]==len(rows) and all(r["href"] is None for r in tech["items"])
    assert all(q.lstrip().startswith("SELECT") for q in queries)


def test_stable_pages_scope_and_filters(api):
    client,_=api
    def get(**params):
        return client.get("/api/operations/activity",params=params,headers={"x-test-role":"manager"})
    whole=get().json()
    pages=[get(page=i,page_size=3).json() for i in range(1,5)]
    assert [r["id"] for p in pages for r in p["items"]]==[r["id"] for r in whole["items"]]
    assert get(page=999,page_size=3).json()["items"]==pages[-1]["items"]
    assert get(account_id="global").json()["total"]==2
    assert get(account_id=A,module="sync",actor="system").json()["total"]==1
    assert get(account_id=A,module="sync",actor="employee").json()["total"]==0
    assert get(account_id="disabled").status_code==404
    assert get(module="unknown").status_code==422 and get(page_size=101).status_code==422


def test_send_receipt_replaces_the_linked_message_and_keeps_its_identity(api):
    client,_=api
    engine=client.app.state.test_engine
    headers={"x-test-role":"manager"}
    key=(A,"wb-1",SECRET)

    def page():
        return client.get("/api/operations/activity",params={"module":"chats","account_id":A},headers=headers).json()["items"]

    with Session(engine) as db:
        db.add(ChatSendReceipt(account_id=A,wb_chat_id=key[1],request_id=key[2],actor_user_id=4,
                               text_sha256=SECRET,status="pending",created_at=AT,updated_at=AT))
        db.commit()
        pending=next(x for x in page() if x["id"].startswith("chat_send-"))
        assert pending["actor_id"]==4 and pending["result"]=="Ожидает подтверждения" and SECRET not in str(pending)
        row=db.get(ChatSendReceipt,key)
        row.status="indeterminate"
        row.updated_at=AT+timedelta(seconds=2)
        db.commit()
        unsure=next(x for x in page() if x["id"]==pending["id"])
        assert unsure["result"]=="Результат не установлен"
        db.add(Message(id=20,account_id=A,chat_id=1,sender="seller",delivery_status="sent",actor_user_id=4,
                       wb_event_id="local-new",occurred_at=AT+timedelta(seconds=3),text=SECRET))
        row.message_id, row.status, row.updated_at=20, "sent", AT+timedelta(seconds=3)
        db.commit()
        done=page()
        assert len(done)==2 and "message-20" not in [x["id"] for x in done]
        assert next(x for x in done if x["id"]==pending["id"])["result"]=="Отправлено"
        assert page()==done


def test_incident_start_and_recovery_only_and_rename(api):
    client,_=api
    with Session(client.app.state.test_engine) as db:
        db.add(InfrastructureIncident(id=1,account_id=A,condition_key=SECRET,component=SECRET,issue_code="source_error",
                    first_seen_at=AT,last_seen_at=AT+timedelta(minutes=1),resolved_at=AT+timedelta(minutes=5)))
        db.add(UserAccessEvent(action="rename",actor_user_id=4,subject_user_id=4,occurred_at=AT))
        db.commit()
    def items(module): return client.get("/api/operations/activity",params={"module":module},headers={"x-test-role":"developer"}).json()["items"]
    incidents=items("infrastructure")
    assert [r["result"] for r in incidents] == ["Сбой устранён","Сбой зафиксирован"]
    assert [r["at"] for r in incidents] == ["2026-12-04T23:05:00Z","2026-12-04T23:00:00Z"]
    assert all(r["actor_kind"]=="system" and r["href"] is None for r in incidents)
    assert SECRET not in str(incidents)
    assert "Изменено имя учётной записи" in {r["action"] for r in items("access")}
