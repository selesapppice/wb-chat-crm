from datetime import datetime, timedelta, timezone
from pathlib import Path
import json

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, Chat, SellerProductDetail, SellerProductFeedbackReport
from app.seller_product_health import product_source_health, SELLER_PRODUCT_SOURCES
from app.source_status import OFFICIAL_READ_SOURCES

NOW = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)


def test_scoped_counts_freshness_and_no_fake_success():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([Account(id="a", name="A", token_env="TEST"), Account(id="b", name="B", token_env="TEST")])
        db.add_all([Chat(account_id="a", wb_chat_id=str(i), article=nm, is_demo=demo)
                    for i, nm, demo in [(1,"12",False),(2,"12",False),(3,"13",False),(4,"14",True)]])
        db.add(Chat(account_id="b", wb_chat_id="x", article="12"))
        for account, nm, kind, hours in [("a","12","catalog",1),("a","12","prices",1),
                                         ("a","13","prices",25),("a","14","catalog",0),
                                         ("a","999","catalog",0),("b","12","catalog",0)]:
            db.add(SellerProductDetail(account_id=account,nm_id=nm,kind=kind,
                                       observed_at=NOW-timedelta(hours=hours),facts_json="{}"))
        db.commit()
        rows = {r["id"]:r for r in product_source_health(db,"a",NOW)}
        catalog = rows["seller_product_catalog"]
        assert catalog["coverage"] == dict(products=1,total_products=2,chats=2,total_chats=3)
        assert catalog["status"] == "partial" and catalog["age_seconds"] == 3600
        prices = rows["seller_product_prices"]
        assert prices["status"] == "stale" and prices["age_seconds"] == 25*3600
        assert prices["last_data_at"] == (NOW-timedelta(hours=1)).isoformat()
        assert rows["seller_product_feedback"]["status"] == "pending"
        assert not any(r["can_retry"] or r["last_success_at"] or r["last_attempt_at"] for r in rows.values())
        assert not set(SELLER_PRODUCT_SOURCES) & OFFICIAL_READ_SOURCES
        db.add(SellerProductFeedbackReport(account_id="a",nm_id="12",observed_at=NOW,
                    period_from=NOW.date(),period_to=NOW.date(),facts_json="{}"))
        db.add(SellerProductFeedbackReport(account_id="a",nm_id="13",observed_at=NOW,
                    period_from=NOW.date(),period_to=NOW.date(),facts_json="{}"))
        db.commit()
        assert product_source_health(db,"a",NOW)[2]["status"] == "saved"
        assert all(r["status"] == "pending" for r in product_source_health(db,"absent",NOW))
    engine.dispose()


def test_monitor_shows_manual_sources_without_retry():
    from playwright.sync_api import sync_playwright
    app=Path(__file__).resolve().parents[1]/"app"
    row=dict(id="seller_product_prices",label="Цены и скидки Seller",status="stale",
             status_label="Нужно обновить",last_data_at=NOW.isoformat(),age_seconds=90000,
             manual_import=True,can_retry=False,result_label="Товары 36 из 71 · чаты 2726 из 9084",
             retry_reason="Обновление вручную через открытый кабинет AdsPower.")
    payload=dict(accounts=[dict(id="a",name="A",token_configured=True,sid_confirmed=True,sources=[row])])
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        page=browser.new_page(viewport={"width":390,"height":800})
        calls=[]
        def route(r):
            calls.append(r.request.url)
            if r.request.url.endswith("/api/source-status"):
                return r.fulfill(json=payload)
            if r.request.url=="http://127.0.0.1:8123/":
                return r.fulfill(content_type="text/html",body='<div id="syncSourcePanel"></div>')
            raise AssertionError("Unexpected network")
        page.route("**/*",route)
        page.goto("http://127.0.0.1:8123/")
        page.add_style_tag(content=(app/"static/sync_sources.css").read_text(encoding="utf8"))
        page.add_script_tag(content=(app/"static/sync_sources.js").read_text(encoding="utf8"))
        page.evaluate("window.SyncSources.load('a')")
        text=page.locator(".source-card").inner_text()
        assert "Последние данные" in text and "Возраст самых ранних данных" in text
        assert "Последний успех" not in text and "Последняя попытка" not in text
        assert "36 из 71" in text and "Обновление вручную" in text
        assert page.locator("[data-source-retry]").count()==0
        assert all(url.startswith("http://127.0.0.1:8123/") for url in calls)
        browser.close()
