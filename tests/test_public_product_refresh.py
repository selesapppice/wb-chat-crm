import asyncio
import httpx
import pytest
from sqlalchemy import select
from tests.test_seller_full_product import sessions as sessions
from app.models import SellerProductDetail
from app.public_product_refresh import refresh_public

URLS={n:f"https://basket-01.wbbasket.ru/vol0/part0/{n}/info/ru/card.json" for n in ("123","124")}

@pytest.mark.parametrize("failure",[None,"second_http","wrong_article","changed_scope"])
def test_complete_pass_is_atomic_and_scope_checked(sessions,monkeypatch,failure):
    import app.public_product_refresh as module
    calls=[]
    def handler(request):
        nm=request.url.path.split("/")[3]
        calls.append(nm)
        assert not request.headers.get("authorization") and not request.headers.get("cookie")
        if nm=="124" and failure=="second_http":return httpx.Response(429)
        return httpx.Response(200,json={"nm_id":999 if failure=="wrong_article" else int(nm),
                                       "imt_name":"Товар "+nm,"options":[{"name":"Материал","value":"пластик"}]})
    if failure=="changed_scope":
        ids=iter(["sid-zhelezoglo","different"])
        monkeypatch.setattr(module,"expected_supplier_id",lambda *a:next(ids))
    task=refresh_public(sessions,sources=URLS,transport=httpx.MockTransport(handler),pause=0)
    if failure:
        with pytest.raises((ValueError,RuntimeError)):asyncio.run(task)
    else:
        assert asyncio.run(task)==2
    with sessions() as db:
        rows=db.scalars(select(SellerProductDetail).where(SellerProductDetail.kind=="public")).all()
        assert len(rows)==(0 if failure else 2)
        assert all(r.account_id=="zhelezoglo" for r in rows)
