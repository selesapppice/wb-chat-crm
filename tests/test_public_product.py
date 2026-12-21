import pytest
from app.public_product import project_public_card,validate_url

def test_observed_manifest_and_refresh_tool_are_in_release():
    import json
    from tools.package_release import included_files, ROOT
    manifest=ROOT/"app"/"public_product_sources.json"
    refresh = ROOT/"tools"/"sync_public_product.py"
    assert manifest.is_file() and refresh.is_file()
    if (ROOT / ".git").exists():
        files = included_files()
        assert manifest in files and refresh in files
    else:
        with pytest.raises(RuntimeError, match="Git"):
            included_files()
    sources=json.loads(manifest.read_text(encoding="utf-8"))
    assert sources
    for nm,url in sources.items():assert validate_url(url,nm)==url

def test_fetch_rejects_errors_redirects_oversize_and_wrong_product():
    import httpx
    from app.public_product import fetch_public_card
    url="https://basket-36.wbbasket.ru/vol7841/part784149/784149102/info/ru/card.json"
    cases=[(200,{"nm_id":784149102,"imt_name":"Камера"}),(200,{"nm_id":1,"imt_name":"Другой"}),
           (403,{}),(302,{})]
    for status,body in cases:
        def handler(request, status=status, body=body):
            assert not request.headers.get("authorization") and not request.headers.get("cookie")
            return httpx.Response(status,json=body)
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            if status==200 and body["nm_id"]==784149102:
                assert fetch_public_card(client,url,"784149102")["title"]=="Камера"
            else:
                with pytest.raises((ValueError,httpx.HTTPStatusError)):
                    fetch_public_card(client,url,"784149102")
    with httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(200,content=b" "*2000001))) as client:
        with pytest.raises(ValueError,match="public_product_size"):
            fetch_public_card(client,url,"784149102")


def test_observed_card_projection_is_exact_and_excludes_private_data():
    raw={"nm_id":784149102,"imt_name":"Камера","description":"Описание",
         "nm_uuid":"private","options":[{"name":"Материал","value":"пластик","charc_type":1}],
         "price":4500,"token":"private"}
    result=project_public_card(raw,"784149102")
    assert result["characteristics"]==[{"name":"Материал","value":"пластик"}]
    assert "price" not in result and "nm_uuid" not in result and "token" not in result
    with pytest.raises(ValueError):project_public_card(raw,"123")
    url="https://basket-36.wbbasket.ru/vol7841/part784149/784149102/info/ru/card.json"
    assert validate_url(url,"784149102")==url
    observed="https://mow-basket-cdn-36.geobasket.ru/vol5252/part525216/525216154/info/ru/card.json"
    assert validate_url(observed,"525216154")==observed
    with pytest.raises(ValueError):validate_url(observed.replace("mow-basket-cdn-36","unknown"),"525216154")
    for bad in (url+"?token=x",url.replace("https:","http:"),url.replace("wbbasket.ru","evil.invalid")):
        with pytest.raises(ValueError):validate_url(bad,"784149102")
