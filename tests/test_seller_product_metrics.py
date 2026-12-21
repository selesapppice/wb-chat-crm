"""Observed Seller product analytics: periods, empty history, isolation, atomic writes."""
import asyncio
import copy
import json
from datetime import date, datetime, timezone
from types import SimpleNamespace
import pytest
from sqlalchemy import select
from tests.test_seller_full_product import sessions as sessions
from app.models import SellerProductDetail, Chat
from app.seller_product_details import save_product_details, seller_product_for
from app.seller_product_metrics import normalise_metric, sync_product_metrics, METRIC_URLS
from app.seller_metrics_summary import seller_metrics_summary

FUNNEL={"error":False,"data":{"start":"2026-12-01","end":"2026-12-07","openCardCount":250,
 "addToCartCount":26,"orderCount":6,"buyoutCount":0,"addToCartPercent":10,"orderPercent":23,"buyoutPercent":0}}
ORDERS={"error":False,"data":{"orders":[{"dt":"2026-12-06","count":1},{"dt":"2026-12-07","count":2}]}}
PRICES={"error":False,"data":{"minPrice":2361,"currentPrice":3084,"maxPrice":6761,
 "firstDt":"2025-12-14","lastDt":"2026-12-06",
 "prices":[{"dt":"2025-12-14","price":2811},{"dt":"2026-12-06","price":3084}]}}
EMPTY={"error":False,"data":{"minPrice":0,"currentPrice":0,"maxPrice":0,
 "firstDt":"0001-01-01","lastDt":"0001-01-01","prices":[]}}
BODIES={"funnel":FUNNEL,"orderHistory":ORDERS,"priceHistory":PRICES}


def test_independent_periods_and_empty_are_preserved():
    funnel=normalise_metric("funnel",FUNNEL)
    orders=normalise_metric("orderHistory",ORDERS)
    prices=normalise_metric("priceHistory",PRICES)
    assert (funnel["start"],orders["start"],prices["firstDt"]) == ("2026-12-01","2026-12-06","2025-12-14")
    assert orders["orders"][-1]["count"]==2
    assert prices["currency"]=="RUB" and prices["prices"][-1]["price"]==3084
    assert normalise_metric("priceHistory",EMPTY)=={"available":False}
    zero=copy.deepcopy(FUNNEL)
    for k in ("openCardCount","addToCartCount","orderCount","buyoutCount"):zero["data"][k]=0
    assert normalise_metric("funnel",zero)["orderCount"]==0


@pytest.mark.parametrize("kind,bad",[
 ("funnel",{"data":{}}), ("funnel",{"error":True,"data":FUNNEL["data"]}),
 ("funnel",{"error":False,"data":dict(FUNNEL["data"],orderCount=False)}),
 ("funnel",{"error":False,"data":dict(FUNNEL["data"],start="0001-01-01")}),
 ("orderHistory",{"error":False,"data":{"orders":[]}}),
 ("orderHistory",{"error":False,"data":{"orders":[{"dt":"2026-12-06","count":1},{"dt":"2026-12-06","count":2}]}}),
 ("orderHistory",{"error":False,"data":{"orders":[{"dt":"2026-12-05","count":1},{"dt":"2026-12-07","count":2}]}}),
 ("priceHistory",{"error":False,"data":dict(PRICES["data"],prices=[])}),
 ("priceHistory",{"error":False,"data":dict(PRICES["data"],prices=[{"dt":"2026-12-06","price":0}])}),
 ("priceHistory",{"error":False,"data":dict(PRICES["data"],maxPrice=float("nan"))}),
])
def test_unconfirmed_or_changed_schema_is_rejected(kind,bad):
    with pytest.raises(ValueError):normalise_metric(kind,bad)


def test_summary_filters_cabinets_articles_and_exact_period(sessions):
    with sessions.begin() as db:
        facts={"nmID":123,**{kind:normalise_metric(kind,body) for kind,body in BODIES.items()}}
        assert save_product_details(db,"zhelezoglo","sid-zhelezoglo",["123"],"metrics",[facts],datetime.now(timezone.utc))==1
        db.add(Chat(account_id="zhelezoglo",wb_chat_id="duplicate",article="123"))
        from app.case_services import case_card_payload
        chat=db.scalar(select(Chat).where(Chat.account_id=="zhelezoglo",Chat.article=="123"))
        assert case_card_payload(db,chat)["chat_context"]["order_price"] is None
        row=seller_metrics_summary(db,{"zhelezoglo":"Ж"})["rows"]
        assert len(row)==1 and row[0]["orderCount"]==6
        assert not seller_metrics_summary(db,{"other":"Д"})["rows"]
        assert not seller_metrics_summary(db,{"zhelezoglo":"Ж"},article="124")["rows"]
        assert not seller_metrics_summary(db,{"zhelezoglo":"Ж"},article_unknown=True)["rows"]
        exact=dict(start=date(2026,12,1),end=date(2026,12,7))
        assert len(seller_metrics_summary(db,{"zhelezoglo":"Ж"},**exact)["rows"])==1
        different=seller_metrics_summary(db,{"zhelezoglo":"Ж"},start=date(2026,12,1),end=date(2026,12,31))
        assert different["rows"]==[] and different["unmatched_period"]==1


class Response:
    ok=True
    status=200
    disposed=False
    def __init__(self,body):self.payload=body
    async def body(self):return json.dumps(self.payload).encode()
    async def dispose(self):self.disposed=True


def test_collector_atomic_per_article_and_no_basket(sessions):
    responses=[]
    with sessions.begin() as db:
        row=db.get(SellerProductDetail,("zhelezoglo","124","catalog"))
        row.facts_json=json.dumps({"nmID":124,"inBasket":True})
    async def get(url,**kw):
        assert kw["params"]=={"nm_id":"123"} and kw["max_redirects"]==0
        kind=next(k for k,v in METRIC_URLS.items() if v==url)
        response=Response(BODIES[kind])
        responses.append(response)
        return response
    async def verify():return True
    context=SimpleNamespace(request=SimpleNamespace(get=get))
    assert asyncio.run(sync_product_metrics(context,{},verify,"sid-zhelezoglo",sessions,pause=0))==1
    assert len(responses)==3 and all(r.disposed for r in responses)
    with sessions.begin() as db:
        saved=db.get(SellerProductDetail,("zhelezoglo","123","metrics")).facts_json
    async def bad(url,**kw):
        if url.endswith("price-history"):return Response({"error":True,"data":{}})
        return await get(url,**kw)
    with pytest.raises(ValueError):
        asyncio.run(sync_product_metrics(SimpleNamespace(request=SimpleNamespace(get=bad)),{},verify,
                                         "sid-zhelezoglo",sessions,pause=0))
    with sessions() as db:
        assert db.get(SellerProductDetail,("zhelezoglo","123","metrics")).facts_json==saved
        assert seller_product_for(db,"other",123) is None
