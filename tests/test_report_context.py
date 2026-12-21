import json
from datetime import datetime
from pathlib import Path
import re
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.database import Base
from app.models import Account,Chat,OrderSnapshot,ReviewSnapshot,ManagerReport,ProductSnapshot,ReturnSnapshot
from app.report_context import report_context
from app.reporting import _payload

def test_local_context_requires_same_order_and_account():
    engine=create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        chat=Chat(id=1,account_id="a",wb_chat_id="c",article="123",
                  raw_json='{"goodCard":{"rid":"r","nmID":123}}')
        other=Chat(id=2,account_id="b",wb_chat_id="d",article="123")
        db.add_all([Account(id="a",name="A",token_env="TEST"),Account(id="b",name="B",token_env="TEST"),chat,other,
                    OrderSnapshot(account_id="a",rid="r",nm_id="123",chat_id=1),
                    ProductSnapshot(account_id="a",nm_id="123",card_json=json.dumps(
                        {"nm_id":"123","title":"Lamp","vendor_code":"ART","subject":"Lights"})),
                    ReviewSnapshot(account_id="a",feedback_id="real",rid="r",nm_id="123",rating=4,
                                   original_text="Before",current_text="After"),
                    ReviewSnapshot(account_id="b",feedback_id="wrong",rid="r",nm_id="123",current_text="Foreign"),
                    ReturnSnapshot(account_id="a",request_number="claim-real",rid="r",raw_json='{"nmID":123}'),
                    ReturnSnapshot(account_id="b",request_number="claim-foreign",rid="r",raw_json='{"nmID":123}'),
                    ManagerReport(id=1,account_id="a",chat_id=1,employee_name="E",report_date=datetime(2026,12,7).date())])
        db.commit()
        c=report_context(db,chat)
        assert c["review"]["feedback_id"]=="real" and c["review"]["first_text"]=="Before"
        assert c["review"]["current_text"]=="After" and c["product"]["vendor_code"]=="ART"
        assert c["product"]["subject"]=="Lights"
        assert c["returns"]["linked_numbers"]==["claim-real"]
        row=db.get(ManagerReport,1)
        assert _payload(db,row,other)["related"]=={}
        assert "related" not in _payload(db,row,detail=False)
        row.product_name="Manager edit"; row.review_feedback_id="manual"
        detail=_payload(db,row,chat)
        assert detail["review_feedback_id"]=="manual" and detail["product_name"]=="Manager edit"
        assert detail["related"]["review"]["feedback_id"]=="real"
        chat.article="999"
        assert not report_context(db,chat)["review"]["feedback_id"]
        assert report_context(db,chat)["returns"]["linked_numbers"]==[]
    engine.dispose()


def test_related_panel_is_readable_escaped_and_cleared():
    from playwright.sync_api import sync_playwright
    app=Path(__file__).resolve().parents[1]/"app"
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        page=browser.new_page(viewport={"width":560,"height":850})
        page.route("**/*",lambda r:r.fulfill(content_type="text/html",body=
            '<html data-crm-user-scope="user-1"><div id="reportRelated"><div id="reportRelatedContent"></div></div></html>'))
        page.goto("http://127.0.0.1:8123/")
        page.add_style_tag(content=(app/"static/app.css").read_text(encoding="utf8"))
        page.add_script_tag(content=(app/"static/cabinet-picker.js").read_text(encoding="utf8"))
        page.add_script_tag(content=re.sub(r"\nstart\(\);\s*$","\n",(app/"static/app.js").read_text(encoding="utf8")))
        sample=dict(account_id="a",chat_id=1,review_feedback_id="chosen",
                    related=dict(account_id="a",chat_id=1,product=dict(title="Lamp",vendor_code="ART",subject="Lights"),
                     review=dict(feedback_id="real",first_text="<b>Before</b> Достоинства: Хорошая сборка",current_text="After",rating=4,
                                 first=dict(rating=1,text="<b>Before</b>",pros="Хорошая сборка",cons="<img src=x onerror=alert(1)>",observed_at="2026-12-06T22:00:00Z")),
                     returns=dict(linked_numbers=["C&1","C&1","C2"])))
        page.evaluate("r=>renderReportRelated(r)",sample)
        body=page.locator("#reportRelatedContent")
        text=body.inner_text()
        assert "ART" in text and "Lights" in text and "<b>Before</b>" in text and "After" in text
        assert "другой ID" in text and "07.12.2026" in text
        assert text.count("Хорошая сборка")==1
        assert "Хорошая сборка" in text and "<img src=x onerror=alert(1)>" in text
        assert body.locator("b,img").count()==0
        links=body.locator("nav a")
        assert links.count()==4
        assert links.nth(1).get_attribute("href")=="/workspace?account_id=a&section=reviews&feedback_id=real"
        assert links.nth(2).get_attribute("href")=="/workspace?account_id=a&section=returns&request_number=C%261"
        assert all(links.nth(i).get_attribute("rel")=="noopener" for i in range(4))
        assert body.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
        sample["related"]["account_id"]="b"
        page.evaluate("r=>renderReportRelated(r)",sample)
        assert body.inner_text()=="" and page.locator("#reportRelated").evaluate("e=>e.classList.contains('hidden')")
        browser.close()


def test_new_report_prefills_confirmed_review_and_records_initial_values(monkeypatch):
    from app import reporting
    engine=create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        chat=Chat(id=1,account_id="a",wb_chat_id="c",article="123",
                  raw_json='{"goodCard":{"rid":"r","nmID":123}}')
        db.add_all([Account(id="a",name="A",token_env="TEST"),chat,
                    OrderSnapshot(account_id="a",rid="r",nm_id="123",chat_id=1),
                    ProductSnapshot(account_id="a",nm_id="123",card_json='{"nm_id":"123","title":"Confirmed"}'),
                    ReviewSnapshot(account_id="a",feedback_id="real",rid="r",nm_id="123",rating=3,current_text="Review")])
        db.commit()
        monkeypatch.setattr(reporting,"_local_write",lambda req:None)
        monkeypatch.setattr(reporting,"_actor",lambda req,session:None)
        monkeypatch.setattr(reporting,"_chat",lambda session,cid,account,**kw:chat)
        result=reporting.create_chat_report(1,reporting.CreateReport(account_id="a"),None,db)
        assert result["review_feedback_id"]=="real" and result["product_name"]=="Confirmed"
        assert result["status"]=="draft" and result["negative_result"]=="unresolved"
        row=db.get(ManagerReport,result["id"])
        row.product_name="Edited"; db.commit()
        again=reporting.create_chat_report(1,reporting.CreateReport(account_id="a"),None,db)
        assert again["id"]==result["id"] and again["product_name"]=="Edited"
    engine.dispose()
