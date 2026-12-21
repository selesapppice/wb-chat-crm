"""Sanitised getImt fixtures from the Seller editor, including sibling variants."""
import asyncio
import copy
import json
from datetime import datetime, timezone
from types import SimpleNamespace
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from app.database import Base
from app.models import Account, Chat, InternalWbAccountBinding, SellerProductDetail
from app.seller_product_details import save_product_details, seller_product_for
from app.seller_full_product import FULL_PRODUCT_URL, full_product_rows, sync_full_details

VARIANT = {"nmID": 123, "nmUUID": "PRIVATE", "vendorCode": "CODE-1", "title": "Аккумулятор",
           "description": "Описание товара. " * 100 + chr(10) + "Вторая строка.",
           "brand": {"title": "Бренд", "id": 25}, "tnved": "",
           "dimensions": {"width": 20, "height": 4, "length": 11, "weightBrutto": 0.5},
           "characteristics": [{"type": "Материал корпуса", "value": ["пластик"]},
                               {"type": "Высота предмета", "value": 2.7},
                               {"type": "Нет данных", "value": None},
                               {"type": "Нулевое значение", "value": 0}],
           "sizes": [{"chrtID": 51, "techSize": "0", "wbSize": "", "skus": ["000123"], "price": 25, "currency": "RUB"}],
           "legals": [{"type": 2, "number": "Документ-1", "isEndless": False,
                       "verdict": {"status": "UNKNOWN_CODE", "url": "https://private.invalid/?token=PRIVATE"}}],
           "isAdult": False}
PAYLOAD = {"error": False, "data": {"imtID": 456, "subjectInfo": {"parent": "Электроника", "subject": "Аккумуляторы"},
           "variants": [VARIANT, dict(VARIANT, nmID=124, vendorCode="CODE-2")]}}

@pytest.fixture
def sessions():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine)
    with maker.begin() as db:
        for name in ("zhelezoglo", "other"):
            db.add(Account(id=name, name=name, token_env="TEST"))
            db.add(InternalWbAccountBinding(account_id=name, supplier_id="sid-" + name))
        for nm in ("123", "124"):
            db.add(Chat(account_id="zhelezoglo", wb_chat_id="c"+nm, article=nm))
            db.add(SellerProductDetail(account_id="zhelezoglo", nm_id=nm, kind="catalog",
                 facts_json=json.dumps({"nmID": int(nm), "title": "Товар"}), observed_at=datetime.now(timezone.utc)))
        db.add(Chat(account_id="other", wb_chat_id="other", article="125"))
    yield maker
    engine.dispose()


def test_full_variants_keep_matching_article_and_whitelisted_values(sessions):
    payload = copy.deepcopy(PAYLOAD)
    payload["data"]["variants"].append(dict(VARIANT, nmID=125))
    rows = full_product_rows(payload, "123")
    with sessions.begin() as db:
        assert save_product_details(db, "zhelezoglo", "sid-zhelezoglo", ["123","124","125"], "detail",
                                    rows, datetime.now(timezone.utc)) == 2
        data = seller_product_for(db, "zhelezoglo", "123")["detail"]
        assert data["description"] == VARIANT["description"] and len(data["description"]) > 1000
        assert data["dimensions"]["weightBrutto"] == 0.5
        assert data["characteristics"] == [
            {"name":"Материал корпуса","value":"пластик"}, {"name":"Высота предмета","value":"2.7"},
            {"name":"Нулевое значение","value":"0"}]
        assert data["subject"] == "Аккумуляторы"
        from app.case_services import case_card_payload
        chat = db.scalar(select(Chat).where(Chat.account_id=="zhelezoglo", Chat.article=="123"))
        payload = case_card_payload(db, chat)
        assert payload["card"]["description"] == VARIANT["description"]
        assert payload["card"]["dimensions"]["weight"] == 0.5
        assert payload["chat_context"]["order_price"] is None
        assert "description" in payload["chat_context"]["product_seller_fields"]
        assert data["legals"][0]["verdict"]["status"] == "UNKNOWN_CODE"
        assert "PRIVATE" not in json.dumps(data)
        assert seller_product_for(db, "other", "123") is None
        assert seller_product_for(db, "zhelezoglo", "125") is None
        assert seller_product_for(db, "zhelezoglo", "124")["detail"]["vendorCode"] == "CODE-2"

def test_extra_full_card_fields_are_scoped_and_do_not_keep_document_links(sessions):
    payload = copy.deepcopy(PAYLOAD)
    payload["data"]["isRegionalSizes"] = False
    first = payload["data"]["variants"][0]
    first.update(brand={"title":"Бренд", "id":25, "originalMark":{"isActive":False,
        "expiredAt":"0001-01-01T00:00:00Z", "token":"PRIVATE"}},
        hasPhotoTags=False, isAutoplayingVideo=True,
        autoplay={"enableJamAutoplayingVideo":False, "secret":"PRIVATE"},
        documents={"excludeDocuments":False, "overallVerdict":{"status":0, "isFullyChecked":False},
            "items":[{"id":"PRIVATE", "type":2, "number":"DOC-1",
                      "verdict":{"status":9, "verified":False, "reason":"Проверка WB"},
                      "url":"https://private.invalid/?token=PRIVATE"}]})
    with sessions.begin() as db:
        save_product_details(db,"zhelezoglo","sid-zhelezoglo",["123","124"],"detail",
                             full_product_rows(payload,"123"),datetime.now(timezone.utc))
        detail = seller_product_for(db,"zhelezoglo","123")["detail"]
        sibling = seller_product_for(db,"zhelezoglo","124")["detail"]
        assert detail["brandInfo"] == {"id":25,"originalMark":{"isActive":False,
                                                              "expiredAt":"0001-01-01T00:00:00Z"}}
        assert detail["isRegionalSizes"] is False
        assert detail["hasPhotoTags"] is False and detail["isAutoplayingVideo"] is True
        assert detail["autoplay"] == {"enableJamAutoplayingVideo":False}
        assert detail["documents"]["items"][0]["verdict"]["status"] == 9
        assert detail["documents"]["overallVerdict"]["status"] == 0
        assert "PRIVATE" not in json.dumps(detail) and "https://" not in json.dumps(detail)
        assert "documents" not in sibling and "originalMark" not in sibling["brandInfo"]
        assert seller_product_for(db,"other","123") is None


@pytest.mark.parametrize("change", ["wrong_requested", "duplicate", "bad_characteristics", "bad_id", "error", "empty"])
def test_bad_identity_or_schema_is_not_accepted(change):
    payload = copy.deepcopy(PAYLOAD)
    requested = "123"
    if change == "wrong_requested": requested = "999"
    elif change == "duplicate": payload["data"]["variants"].append(copy.deepcopy(VARIANT))
    elif change == "bad_characteristics": payload["data"]["variants"][0]["characteristics"] = {}
    elif change == "bad_id": payload["data"]["variants"][0]["nmID"] = "123"
    elif change == "error": payload["error"] = True
    elif change == "empty": payload["data"]["variants"] = []
    with pytest.raises(ValueError):
        full_product_rows(payload, requested)


class Response:
    ok = True
    status = 200
    disposed = False
    async def body(self): return json.dumps(PAYLOAD).encode()
    async def dispose(self): self.disposed = True


def test_collector_reads_group_once_and_rechecks_cabinet(sessions):
    calls, responses = [], []
    async def post(url, **kw):
        assert url == FULL_PRODUCT_URL and kw["data"] == {"nmID":123} and kw["max_redirects"] == 0
        calls.append(url)
        response = Response()
        responses.append(response)
        return response
    async def verify(): return True
    context = SimpleNamespace(request=SimpleNamespace(post=post))
    result = asyncio.run(sync_full_details(context, {}, verify, "sid-zhelezoglo", sessions, pause=0))
    assert result == 2 and len(calls) == 1 and all(r.disposed for r in responses)
    with sessions.begin() as db:
        db.query(SellerProductDetail).filter_by(kind="detail").delete()
    checks = iter([True, False])
    async def switched(): return next(checks)
    with pytest.raises(ValueError, match="supplier_changed"):
        asyncio.run(sync_full_details(context, {}, switched, "sid-zhelezoglo", sessions, pause=0))
    with sessions() as db:
        assert not db.scalar(select(SellerProductDetail).where(SellerProductDetail.kind=="detail"))
