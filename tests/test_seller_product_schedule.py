import asyncio
from datetime import datetime, timedelta, timezone
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from app.database import Base
from app.models import Account, Chat, SyncState, SellerProductDetail
from app.config import Settings
from app.seller_product_schedule import refresh_once, permitted, JOBS
from app.seller_product_health import product_source_health

NOW=datetime(2026,12,7,10,tzinfo=timezone.utc)

def setup():
    engine=create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions=sessionmaker(bind=engine)
    with sessions.begin() as db:
        db.add(Account(id="zhelezoglo",name="Z",token_env="TEST"))
        db.add(Chat(account_id="zhelezoglo",wb_chat_id="one",article="123"))
    config=Settings(_env_file=None,app_mode="live",active_accounts="zhelezoglo",
                    seller_product_auto_refresh=True, database_url="sqlite:///test",
                    host="127.0.0.1",adspower_api_url="http://127.0.0.1:50325",
                    allow_send_messages=False,allow_return_actions=False,
                    allow_question_answers=False,allow_review_answers=False)
    return engine,sessions,config


def test_daily_schedule_no_repeat_and_resume_after_sleep():
    engine,sessions,config=setup()
    calls=[]
    async def collect(**kw):
        calls.append(kw)
        return {"catalog":0,"prices":0,"detail":0} if kw.get("product_details") else 0
    try:
        assert asyncio.run(refresh_once(sessions,config,collect,lambda:NOW))==[job for job in JOBS if job!="return_archive"]
        assert asyncio.run(refresh_once(sessions,config,collect,lambda:NOW+timedelta(hours=23)))==[]
        assert len(calls)==4
        assert asyncio.run(refresh_once(sessions,config,collect,lambda:NOW+timedelta(days=3)))==[job for job in JOBS if job!="return_archive"]
        with sessions() as db:
            rows=db.scalars(select(SyncState)).all()
            assert len(rows)==6 and all(r.status=="success" and r.last_result_count==0 for r in rows)
    finally:engine.dispose()


def test_closed_profile_and_rate_limit_keep_last_success_and_values():
    engine,sessions,config=setup()
    with sessions.begin() as db:
        db.add(SyncState(account_id="zhelezoglo",source="public_product_card",status="success",last_sync_at=NOW,last_success_at=NOW))
        db.add(SellerProductDetail(account_id="zhelezoglo",nm_id="123",kind="catalog",
                                  facts_json='{"nmID":123,"stocks":2}',observed_at=NOW-timedelta(days=2)))
        for key in JOBS["product_details"]:
            db.add(SyncState(account_id="zhelezoglo",source=key,status="success",
                             last_success_at=NOW-timedelta(days=2)))
    async def closed(**kw):return None
    async def limited(**kw):raise RuntimeError("seller_http_429")
    async def report(**kw):
        assert kw in ({"product_report":True}, {"product_metrics":True})
        return 0
    try:
        assert asyncio.run(refresh_once(sessions,config,closed,lambda:NOW))==["product_details"]
        with sessions() as db:
            rows=product_source_health(db,"zhelezoglo",NOW,scheduled=True)
            assert rows[0]["status"]=="error" and rows[0]["coverage"]["products"]==1
            assert rows[0]["collection_success_at"]==(NOW-timedelta(days=2)).isoformat()
            assert db.scalar(select(SellerProductDetail)).facts_json=='{"nmID":123,"stocks":2}'
        assert asyncio.run(refresh_once(sessions,config,report,lambda:NOW+timedelta(minutes=30)))==["product_report","product_metrics"]
        assert asyncio.run(refresh_once(sessions,config,limited,lambda:NOW+timedelta(hours=1)))==["product_details"]
        assert asyncio.run(refresh_once(sessions,config,closed,lambda:NOW+timedelta(hours=3)))==[]
        assert asyncio.run(refresh_once(sessions,config,closed,lambda:NOW+timedelta(hours=4)))==["product_details"]
    finally:engine.dispose()


def test_guard_and_cancel():
    engine,sessions,config=setup()
    async def cancelled(**kw):raise asyncio.CancelledError
    try:
        for change in ({"seller_product_auto_refresh":False},{"active_accounts":"darashina"},
                       {"host":"0.0.0.0"},{"allow_send_messages":True},{"app_mode":"demo"},
                       {"adspower_api_url":"https://example.com"}):
            assert not permitted(config.model_copy(update=change))
        try:asyncio.run(refresh_once(sessions,config,cancelled,lambda:NOW))
        except asyncio.CancelledError:pass
        else:raise AssertionError("Cancellation swallowed")
        with sessions() as db:
            assert all(r.status=="error" for r in db.scalars(select(SyncState)))
    finally:engine.dispose()
