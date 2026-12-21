import json
import os
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main, services
from app.case_services import case_card_payload
from app.config import Settings
from app.database import Base
from app.models import Account, Chat, OrderSnapshot, ReturnSnapshot, ReviewSnapshot, ProductSnapshot, SyncState
from app.reporting import get_report_db
from app.workspace_modules import get_workspace_db


@pytest.fixture
def summary_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'summary.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory.begin() as db:
        for cabinet, name, ident in [("zhelezoglo", "Первый", 1), ("darashina", "Второй", 2)]:
            db.add(Account(id=cabinet, name=name, token_env="TEST"))
            good = {"rid": "same-rid", "nmID": 521, "price": 1560.25, "priceCurrency": "BYN",
                    "date": "2026-02-02T22:30:00Z"}
            db.add(Chat(account_id=cabinet, id=ident, wb_chat_id="buyer", buyer_name=name, product=f"Товар {name}",
                        article="521", raw_json=json.dumps({"goodCard": good})))
            db.add(OrderSnapshot(account_id=cabinet, chat_id=ident, rid="same-rid", order_id="101", nm_id="521",
                                 source="marketplace", status="confirm", order_price=5432100, currency="RUB",
                                 raw_json=json.dumps({"order": {"srid": "same-rid", "id": 101},
                                                      "status": {"id": 101, "supplierStatus": "confirm", "wbStatus": "sorted"}})))
            db.add(ReviewSnapshot(account_id=cabinet, feedback_id="review-" + name, rid="same-rid", nm_id="521", rating=4,
                                  status="Виден", status_explicit=True, status_code="visible", status_source="official",
                                  status_observed_at=datetime(2026, 9, 20), review_created_at=datetime(2026, 2, 15),
                                  raw_json=json.dumps({"id": "review-" + name, "parentFeedbackId": "parent",
                                                       "createdDate": "2026-02-11T22:00:00Z"})))
            db.add(ReturnSnapshot(account_id=cabinet, request_number="claim-" + name, rid="same-rid", source="official",
                                  raw_json=json.dumps({"dt": "2026-03-04T23:15:00", "status": 0})))
    yield factory
    engine.dispose()


def test_summary_uses_exact_purchase_dates_and_wb_status(summary_db):
    with summary_db() as db:
        chat = db.get(Chat, 1)
        card = case_card_payload(db, chat)
        purchase = card["chat_context"]
        assert (purchase["order_price"], purchase["currency"], purchase["delivery_status"]) == (1560.25, "BYN", "sorted")
        assert purchase["order_date"] == "2026-02-02T22:30:00Z" and card["review"]["published_at"].startswith("2026-02-11T22")
        assert card["return"]["linked_claims"] == [{"request_number": "claim-Первый", "created_at": "2026-03-04T23:15:00+03:00"}]
        assert card["review"]["feedback_id"] == "review-Первый" and card["review"]["feedback_role"] == "supplement"

        order = db.query(OrderSnapshot).filter_by(account_id=chat.account_id).one()
        order.raw_json = '{"order":{"srid":"same-rid","id":101},"status":{"id":999,"wbStatus":"sold"}}'
        chat.raw_json = '{"goodCard":{"rid":"same-rid","nmID":521,"price":12}}'
        db.flush()
        purchase = case_card_payload(db, chat)["chat_context"]
        assert purchase["delivery_status"] is None and purchase["currency"] is None and purchase["order_price"] is None
        review = db.query(ReviewSnapshot).filter_by(account_id=chat.account_id).one()
        review.review_created_at, review.raw_json = None, "{}"
        db.flush()
        assert case_card_payload(db, chat)["review"]["published_at"] is None

        chat.raw_json = '{"goodCard":{"rid":"same-rid","nmID":888}}'
        db.flush()
        conflict = case_card_payload(db, chat)
        assert conflict["chat_context"]["product_title"] is None and conflict["chat_context"]["nm_id"] is None
        assert conflict["chat_context"]["rid"] is None

        # A conflicting binding must not open another order's return or review.
        chat.raw_json = '{"goodCard":{"rid":"different","nmID":521}}'
        db.flush()
        card = case_card_payload(db, chat)
        assert card["chat_context"]["rid"] is None and card["review"]["feedback_id"] is None
        assert not card["return"]["linked_claims"]


def test_chat_name_wins_over_placeholder_and_never_links_by_article(summary_db):
    with summary_db.begin() as db:
        chat = db.get(Chat, 1)
        chat.raw_json = json.dumps({"goodCard": {"name":"Название из чата", "nmID":521,
                                                 "rid":"same-rid", "price":0, "priceCurrency":""}})
        product = ProductSnapshot(account_id=chat.account_id, nm_id=chat.article,
                                  card_json=json.dumps({"title":"Товар не определён", "nm_id":521}))
        db.add(product)
        for model in (ReturnSnapshot, ReviewSnapshot):
            db.query(model).filter_by(account_id=chat.account_id).update({"rid":"different"})
        db.flush()
        card = case_card_payload(db, chat)
        assert card["card"]["title"] == card["chat_context"]["product_title"] == "Название из чата"
        assert card["chat_context"]["order_price"] is None
        assert card["order"]["blocks"]["product"]["source"] == "chat"
        assert not card["return"]["linked_claims"] and card["review"]["lookup"] == "loading"
        assert card["review"]["feedback_id"] is None
        db.add(SyncState(account_id=chat.account_id, source="feedbacks", status="success"))
        db.flush()
        completed = case_card_payload(db, chat)
        assert completed["review"]["lookup"] == "no_saved_match"
        assert completed["review"]["feedback_id"] is None and not completed["return"]["linked_claims"]
        product.card_json = json.dumps({"title":"Из каталога", "nm_id":521})
        assert case_card_payload(db, chat)["card"]["title"] == "Из каталога"
        product.card_json = json.dumps({"title":"Другой товар", "nm_id":123})
        assert case_card_payload(db, chat)["card"]["title"] == "Название из чата"


def test_zero_with_currency_is_not_a_confirmed_purchase_price(summary_db):
    with summary_db.begin() as db:
        chat = db.get(Chat, 1)
        chat.raw_json = json.dumps({"goodCard": {"name": "Товар", "nmID": 521,
                                                 "rid": "same-rid", "price": 0,
                                                 "priceCurrency": "RUB"}})
        card = case_card_payload(db, chat)
        assert card["chat_context"]["order_price"] is None
        assert card["chat_context"]["currency"] is None


def test_compact_summary_clicks_and_narrow_layout(summary_db, monkeypatch, sign_in_pilot):
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    def database():
        with summary_db() as db:
            yield db

    cfg = Settings(_env_file=None, app_mode="live", database_url="sqlite://", active_accounts="zhelezoglo,darashina")
    for dependency in (main.get_db, get_report_db, get_workspace_db):
        monkeypatch.setitem(main.app.dependency_overrides, dependency, database)
    monkeypatch.setattr(main, "auth_session_factory", summary_db)
    monkeypatch.setattr(main, "settings", cfg)
    monkeypatch.setattr(main, "account_token", lambda *_: "")
    monkeypatch.setattr(services, "account_token", lambda *_: "")
    origin = "http://127.0.0.1:8123"
    client = TestClient(main.app, base_url=origin)
    cookie = sign_in_pilot(client, summary_db)
    errors = []

    def route_local(route):
        request = route.request
        address = urlsplit(request.url)
        if address.netloc != "127.0.0.1:8123":
            errors.append(address.hostname)
            return route.abort()
        client.cookies.clear()
        result = client.request(request.method, address.path + "?" + address.query, headers=request.all_headers(),
                                content=request.post_data_buffer, follow_redirects=False)
        headers = dict(result.headers)
        headers.pop("content-length", None)
        route.fulfill(status=result.status_code, headers=headers, body=result.content)

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
            context = browser.new_context(viewport={"width": 1280, "height": 850}, timezone_id="America/Los_Angeles",
                                          service_workers="block")
            context.add_cookies([cookie])
            context.route("**/*", route_local)
            page = context.new_page()
            page.set_default_timeout(6000)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(origin + "/?account_id=zhelezoglo&chat_id=1")
            page.locator('[data-chat-id="1"]').click()
            order, claim, review = [page.locator("#header" + name) for name in ("Order", "Return", "Review")]
            for value in ["Товар Первый", "WB 521", "03.02.2026", "BYN", "sorted"]:
                expect(order).to_contain_text(value)
            expect(claim).to_contain_text("04.03.2026")
            for value in ["12.02.2026", "4 из 5 ★", "Дополнение WB", "Виден"]:
                expect(review).to_contain_text(value)
            for width in (1280, 390):
                page.set_viewport_size({"width": width, "height": 844})
                head = page.locator(".conversation-head").bounding_box()
                for action in ("#orderButton", "#reportButton", "#askProductAI"):
                    bounds = page.locator(action).bounding_box()
                    assert head["x"] - 1 <= bounds["x"] and bounds["x"] + bounds["width"] <= min(width, head["x"] + head["width"]) + 1
                expect(order).to_be_hidden()
                order_action = page.locator("#orderButton")
                expect(order_action).to_have_attribute("aria-describedby", "headerOrder")
                for button, tab in [(order_action, "order"), (claim, "return"), (review, "review")]:
                    bounds = button.bounding_box()
                    assert 0 <= bounds["x"] and bounds["x"] + bounds["width"] <= width + 1
                    assert button.evaluate("(el) => el.scrollWidth <= el.clientWidth + 1")
                    button.click()
                    expect(page.locator(f'[data-order-panel="{tab}"]')).to_be_visible()
                    if tab == "order":
                        expect(page.locator("#drawerDeliveryStatus")).to_have_text("sorted")
                    elif tab == "return":
                        href = page.locator("#drawerClaimLink").get_attribute("href")
                        params = parse_qs(urlsplit(href).query)
                        assert params["account_id"] == ["zhelezoglo"] and params["request_number"] == ["claim-Первый"]
                    else:
                        href = page.locator('[data-order-panel="review"] [data-review-links] a').get_attribute("href")
                        params = parse_qs(urlsplit(href).query)
                        assert params["account_id"] == ["zhelezoglo"] and params["feedback_id"] == ["review-Первый"]
                    page.locator('[data-close="orderDrawer"]').first.click()
                expect(page.locator("#messages")).to_be_visible()
            page.goto(origin + "/?account_id=darashina&chat_id=2")
            expect(order).to_contain_text("Товар Второй")
            review.click()
            next_href = page.locator('[data-order-panel="review"] [data-review-links] a').get_attribute("href")
            params = parse_qs(urlsplit(next_href).query)
            assert params["account_id"] == ["darashina"] and params["feedback_id"] == ["review-Второй"]
            with summary_db.begin() as db:
                db.add(SyncState(account_id="zhelezoglo", source="feedbacks", status="success"))
                db.add(ProductSnapshot(account_id="zhelezoglo", nm_id="521",
                       card_json=json.dumps({"title":"Товар не определён", "nm_id":521})))
                for model in (ReturnSnapshot, ReviewSnapshot):
                    db.query(model).filter_by(account_id="zhelezoglo").update({"rid":"different"})
            page.goto(origin + "/?account_id=zhelezoglo&chat_id=1")
            expect(order).to_contain_text("Товар Первый")
            expect(review).to_contain_text("Пока не привязан")
            expect(claim).to_contain_text("Нет совпадения по заказу")
            review.click()
            expect(page.locator("#drawerReviewLookup")).to_contain_text("нет совпадения по номеру")
            expect(page.locator("#drawerReviewStatus")).to_be_hidden()
            expect(page.locator("#drawerReviewLookup")).to_be_visible()
            expect(page.locator("#drawerOriginalReview")).to_be_hidden()
            expect(page.locator("#drawerCurrentReview")).to_be_hidden()
            expect(page.locator("#drawerSellerAnswerCard")).to_be_hidden()
            expect(page.locator('[data-order-panel="review"]')).not_to_contain_text("Упоминания отзыва")
            assert not errors
            context.close()
            browser.close()
    finally:
        client.close()
