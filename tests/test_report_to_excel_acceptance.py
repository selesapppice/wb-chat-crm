"""AT-03/AT-07: one browser journey, production routes, one disposable local database."""
import json
import os
import re
import socket
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main
from app.activity_journal import get_journal_db
from app.database import Base
from app.models import Account, Chat, ChatSendReceipt, CrmOwner, Message, ProductSnapshot, User
from app.negative_feedback import get_negative_db
from app.report_export import get_export_db
from app.reporting import get_report_db
from app.user_auth import AUTH_COOKIE, issue_session
from app.workspace_modules import get_workspace_db


CAB, SKU, CHAT, DAY = "zhelezoglo", "432100", 31, "2026-12-05"


def sheet_rows(file, index, header):
    """Keep sheet numeric cells numeric when comparing the actual download."""
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with ZipFile(file) as workbook:
        assert workbook.testzip() is None
        sheet = ET.fromstring(workbook.read(f"xl/worksheets/sheet{index}.xml"))
    result, headings = [], {}
    for row in sheet.findall(f".//{ns}sheetData/{ns}row"):
        cells = {}
        for cell in row.findall(ns+"c"):
            col = re.match("[A-Z]+",cell.attrib["r"])[0]
            numeric = cell.find(ns+"v")
            cells[col] = Decimal(numeric.text) if numeric is not None else "".join(cell.itertext())
        if header in cells.values():
            headings = cells
        elif headings:
            result.append({label:cells.get(col) for col,label in headings.items()})
    assert headings, f"Missing XLSX header {header}"
    return result


def test_chat_report_two_operations_analytics_download_and_return(tmp_path, monkeypatch):
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    engine = create_engine(f"sqlite:///{tmp_path/'acceptance.db'}",connect_args={"check_same_thread":False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine,expire_on_commit=False)
    with factory.begin() as db:
        db.add(Account(id=CAB,name="Тестовый кабинет",token_env="UNUSED_TEST_TOKEN"))
        user=User(id=4,login="fixture-operator",display_name="Оператор теста",role="manager",password_hash="unused",password_salt="unused")
        db.add(user)
        db.add(Chat(id=CHAT,account_id=CAB,wb_chat_id="fixture-chat",article=SKU,product="Тестовая чашка",unread=0))
        db.add(ProductSnapshot(account_id=CAB,nm_id=SKU,card_json=json.dumps({"nm_id":SKU,"title":"Тестовая чашка","subject":"Посуда"})))
        db.flush()
        db.add(CrmOwner(singleton=1, user_id=user.id, claimed_via="first_setup"))
        token = issue_session(db,user)
        stamp = datetime(2026,12,5,10,tzinfo=timezone.utc)
        db.add(Message(id=55,account_id=CAB,chat_id=CHAT,wb_event_id="local-fixture",sender="seller",
                       actor_user_id=4,text="Сохранённый тестовый ответ",delivery_status="sent",occurred_at=stamp))
        db.flush()
        db.add(ChatSendReceipt(account_id=CAB,wb_chat_id="fixture-chat",request_id="fixture-receipt",actor_user_id=4,
                               text_sha256="fixture",status="sent",message_id=55,created_at=stamp,updated_at=stamp))

    def database():
        with factory() as db:
            yield db
    for dep in (main.get_db,get_report_db,get_export_db,get_workspace_db,get_negative_db,get_journal_db):
        monkeypatch.setitem(main.app.dependency_overrides,dep,database)
    monkeypatch.setattr(main,"auth_session_factory",factory)

    def reject_network(*args,**kwargs):
        raise AssertionError("This acceptance test has no external transport")
    monkeypatch.setattr(httpx.HTTPTransport,"handle_request",reject_network)
    monkeypatch.setattr(httpx.AsyncHTTPTransport,"handle_async_request",reject_network)
    listener=socket.socket()
    listener.bind(("127.0.0.1",0))
    listener.listen()
    origin=f"http://127.0.0.1:{listener.getsockname()[1]}"
    # Disable the application's production workers. Only serve this synthetic fixture.
    server=uvicorn.Server(uvicorn.Config(main.app,lifespan="off",log_level="error",access_log=False))
    worker=threading.Thread(target=server.run,kwargs={"sockets":[listener]},daemon=True)
    worker.start()
    client=TestClient(main.app,base_url=origin)
    client.cookies.set(AUTH_COOKIE,token)
    failures, errors, creation = [], [], []

    def serve(route):
        req=route.request
        url=urlsplit(req.url)
        if url.scheme+"://"+url.netloc != origin:
            failures.append(("external",url.hostname))
            return route.abort()
        if req.method not in {"GET","HEAD"} and not re.fullmatch(r"/api/(?:chats/\d+/(?:read|reports)|reports/\d+(?:/operations(?:/\d+)?)?)",url.path):
            failures.append((req.method,url.path))
            return route.abort()
        if url.path == "/favicon.ico":
            return route.fulfill(status=204)
        return route.continue_()

    try:
        until=time.monotonic()+5
        while not server.started and worker.is_alive() and time.monotonic()<until:
            time.sleep(.02)
        assert server.started, f"worker_alive={worker.is_alive()} should_exit={server.should_exit}"
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
            context=browser.new_context(viewport={"width":1280,"height":920},service_workers="block",accept_downloads=True)
            context.add_cookies([{"name":AUTH_COOKIE,"value":token,"url":origin}])
            context.route("**/*",serve)
            page=context.new_page()
            page.set_default_timeout(7000)
            page.on("pageerror",lambda e: errors.append(str(e)))
            page.on("response", lambda r: failures.append((r.status,urlsplit(r.url).path)) if r.status>=400 else None)
            page.goto(f"{origin}/?account_id={CAB}&chat_id={CHAT}")
            expect(page.locator("#chatReportStatus")).to_have_text("Отчёт отсутствует")
            page.get_by_role("button", name="Создать отчёт", exact=True).click()
            form=page.locator("#reportForm")
            expect(form).to_be_visible()
            expect(page.locator("#chatReportStatus")).to_have_text("Отчёт требует заполнения")
            report=int(page.locator("#chatReportList [data-report-id]").first.get_attribute("data-report-id"))
            path=f"/api/reports/{report}"
            form.locator("[name=report_date]").fill(DAY)
            form.locator("[name=employee_name]").fill("Оператор теста")
            with page.expect_response(lambda r:r.request.method=="PATCH" and urlsplit(r.url).path==path
                                      and r.request.post_data_json.get("comment")=="Обращение принято"):
                form.locator("[name=comment]").fill("Обращение принято")
            assert client.get(path,params={"account_id":CAB}).json()["comment"]=="Обращение принято"
            # The first POST commits normally. Delay only the browser's consumption of its receipt.
            page.evaluate("""operationPath => {
                const fetchOriginal = window.fetch;
                let first = true;
                const gate = new Promise(resolve => { window.releaseFirstOperation = resolve; });
                window.fetch = async (...args) => {
                    const response = await fetchOriginal(...args);
                    if (first && args[1]?.method === 'POST' && new URL(response.url).pathname === operationPath) {
                        first = false;
                        await gate;
                    }
                    return response;
                };
            }""", path + "/operations")
            receipts = []
            for kind, rub in (("in_lk","100.25"),("reverse_logistics","40.50")):
                page.locator("#addReportOperation").click()
                op_form=page.locator("#reportOperationForm")
                op_form.locator("[name=operation_date]").fill(DAY)
                op_form.locator("[name=operation_type]").select_option(kind)
                op_form.locator("[name=amount_rub]").fill(rub)
                if kind=="in_lk":
                    op_form.locator("[name=return_request_number]").fill("TEST-CLAIM-1")
                else:
                    page.evaluate("window.releaseFirstOperation()")
                    expect(page.locator("#reportOperationsList [data-operation-id]")).to_have_count(1)
                    expect(op_form).to_be_visible()
                    expect(op_form.locator("[name=amount_rub]")).to_have_value(rub)
                    expect(op_form.locator("[name=operation_type]")).to_have_value(kind)
                    op_form.locator("[name=purpose]").fill("Обратная перевозка")
                with page.expect_response(lambda r:r.request.method=="POST" and urlsplit(r.url).path==path+"/operations") as added:
                    op_form.locator("#saveReportOperation").click()
                assert added.value.ok
                receipts.append(added.value)
            expect(page.locator("#reportOperationsList [data-operation-id]")).to_have_count(2)
            creation.extend((receipt.request.post_data_json, receipt.json()["id"]) for receipt in receipts)
            page.locator("#completeReport").click()
            expect(page.locator("#reportSaveState")).to_contain_text("завершён")

            repeated=client.post(f"/api/chats/{CHAT}/reports",json={"account_id":CAB})
            assert repeated.is_success and repeated.json()["id"]==report
            assert len(creation)==2
            for payload, op_id in creation:
                retried=client.post(path+"/operations",json=payload)
                assert retried.is_success and retried.json()["id"]==op_id
            detail=client.get(path,params={"account_id":CAB}).json()
            assert detail["status"]=="complete" and len(detail["operations"])==2
            history=client.get(path+"/history",params={"account_id":CAB}).json()["history"]
            actions=[h["event"] for h in history]
            assert actions.count("report_created")==1 and actions.count("operation_created")==2
            assert any(row["changes"].get("comment",{}).get("after")=="Обращение принято" for row in history)

            page.locator('#reportModal [data-close="reportModal"]').click()
            page.get_by_role("link",name="Аналитика",exact=True).click()
            page.locator("[data-analytics-tab=products]").click()
            main_panel=page.locator("[data-an-main]")
            main_panel.get_by_role("button",name="Тестовый кабинет").click()
            main_panel.get_by_role("button",name="Посуда").click()
            main_panel.locator("button[data-an-row]").filter(has_text=SKU).click()
            expect(main_panel.locator(".an-kpis>div").filter(has_text="Сумма операций")).to_contain_text("140,75")
            expect(main_panel.locator(".an-kpis>div").filter(has_text="Вернули покупателям")).to_contain_text("100,25")
            expect(main_panel.locator(".an-kpis>div").filter(has_text="Расходы на решение проблем")).to_contain_text("40,50")
            expect(main_panel.locator("[data-an-setting=sourceKind], [data-an-source-heading]")).to_have_count(0)
            page.locator("[data-analytics-tab=finance]").click()
            finance=page.locator("[data-finance]")
            expect(finance.locator("[data-fin-group=returns] strong")).to_contain_text("100,25")
            expect(finance.locator("[data-fin-group=expenses] strong")).to_contain_text("40,50")
            expect(finance.locator("[data-fin-product] .fin-return strong")).to_contain_text("100,25")
            expect(finance.locator("[data-fin-product] .fin-expense strong")).to_contain_text("40,50")
            finance.locator("[data-fin-product]").click()
            expect(finance.locator("[data-fin-article]")).to_have_value(SKU)
            links = finance.locator("[data-fin-records] li strong > a[href*='operation_id=']")
            expect(links).to_have_count(2)
            targets = [link.get_attribute("href") for link in links.all()]
            queries = [parse_qs(urlsplit(target).query) for target in targets]
            assert {int(q["operation_id"][0]) for q in queries} == {i for _, i in creation}
            assert all(q["account_id"] == [CAB] and q["chat_id"] == [str(CHAT)] and
                       q["report_id"] == [str(report)] for q in queries)
            page.set_viewport_size({"width":390,"height":840})
            finance.locator("[data-fin-type=reverse_logistics]").click()
            expect(finance.locator("[data-fin-records] li")).to_have_count(1)
            expect(finance.locator("[data-fin-records] li")).to_contain_text("40,50")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            with page.expect_download() as financial_download:
                finance.locator("[data-fin-export]").click()
            cash_book=tmp_path/"finance.xlsx"
            financial_download.value.save_as(cash_book)
            fin_product,=sheet_rows(cash_book,3,"Артикул WB")
            assert fin_product["Вернули покупателям, ₽"] == Decimal("100.25")
            assert fin_product["Расходы на решение проблем, ₽"] == Decimal("40.50")
            fin_op,=sheet_rows(cash_book,4,"ID операции")
            assert fin_op["Сумма, ₽"] == Decimal("40.50")
            page.set_viewport_size({"width":1280,"height":920})
            page.locator("[data-section=reports]").click()
            with page.expect_download() as downloaded:
                page.locator("#reportHistoryExcel").click()
            book=tmp_path/"history.xlsx"
            downloaded.value.save_as(book)
            report_rows=sheet_rows(book,1,"ID отчёта")
            op_rows=sheet_rows(book,2,"ID операции")
            assert len(report_rows)==1 and report_rows[0]["ID отчёта"]==str(report)
            assert {r["ID отчёта"] for r in op_rows}=={str(report)}
            assert len(op_rows)==2 and {r["ID операции"] for r in op_rows}=={str(i) for _,i in creation}
            amounts=sorted(r["Сумма, ₽"] for r in op_rows)
            assert amounts==[Decimal("40.50"),Decimal("100.25")] and sum(amounts)==Decimal("140.75")
            page.locator("[data-report-view=summary]").click()
            period=page.locator("#reportSummaryFilters")
            period.locator("[name=anchor]").fill(DAY)
            period.locator("[name=article]").fill(SKU)
            period.get_by_role("button",name="Показать").click()
            export_link=page.locator("#reportSummaryExcel")
            expect(export_link).to_have_attribute("href",re.compile("article="+SKU))
            with page.expect_download() as downloaded_summary:
                export_link.click()
            summary_book=tmp_path/"period.xlsx"
            downloaded_summary.value.save_as(summary_book)
            totals,=sheet_rows(summary_book,1,"Показатели")
            product,=sheet_rows(summary_book,4,"Артикул WB")
            assert totals["Показатели"]=="Итого" and product["Артикул WB"]==SKU
            for row in (totals,product):
                assert (row["Отчёты"],row["Завершённые"],row["Операции"],row["Сумма операций, ₽"])==(1,1,2,Decimal("140.75"))
                assert row["Возвраты покупателям, ₽"] == fin_product["Вернули покупателям, ₽"]
                assert row["Расходы на решение проблем, ₽"] == fin_product["Расходы на решение проблем, ₽"]
            staff=client.get("/api/workspace/analytics/staff",params={"account_id":CAB,"period":"all","kind":"chat"}).json()
            assert staff["totals"]["chat"]==1 and staff["total_items"]==1
            counted,=staff["items"]
            sent,=client.get("/api/operations/activity",params={"account_id":CAB,"actor":"employee","module":"chats"}).json()["items"]
            assert sent["result"]=="Отправлено" and sent["actor_id"]==counted["employee_id"]==4
            for record in (sent,counted):
                query=parse_qs(urlsplit(record["href"]).query)
                assert query["chat_id"]==[str(CHAT)] and query["account_id"]==[CAB]
            page.goto(origin+targets[0])
            op_id=parse_qs(urlsplit(targets[0]).query)["operation_id"][0]
            expect(page.locator(f'#reportOperations [data-operation-id="{op_id}"]')).to_be_focused()
            expect(page.locator("#chatReportList [data-report-id]")).to_have_count(1)
            assert urlsplit(page.url).query and not failures and not errors,(failures,errors)
            browser.close()
    finally:
        client.close()
        server.should_exit=True
        worker.join(timeout=5)
        listener.close()
        engine.dispose()
