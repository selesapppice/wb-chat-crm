"""Projection of a public card.json URL observed in the browser, never a basket guess."""
import re
from urllib.parse import urlsplit
from .seller_product_details import _article, _clean, _LONG_TEXT

def validate_url(url, nm_id):
    nm = _article(nm_id)
    p = urlsplit(url)
    if (not nm or p.scheme != "https" or not (re.fullmatch(r"basket-[0-9]+\.wbbasket\.ru", p.netloc) or re.fullmatch(r"mow-basket-cdn-[0-9]+\.geobasket\.ru", p.netloc))
        or p.query or p.fragment or p.path != f"/vol{int(nm)//100000}/part{int(nm)//1000}/{nm}/info/ru/card.json"):
        raise ValueError("public_product_url")
    return url

def fetch_public_card(client, url, nm_id):
    url = validate_url(url, nm_id)
    with client.stream("GET", url, follow_redirects=False) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("public_product_status")
        chunks, size = [], 0
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > 2_000_000:
                raise ValueError("public_product_size")
            chunks.append(chunk)
        import json
        return project_public_card(json.loads(b"".join(chunks)), nm_id)


def project_public_card(payload, nm_id):
    nm = _article(nm_id)
    if not isinstance(payload,dict) or not nm or type(payload.get("nm_id")) is not int or str(payload["nm_id"]) != nm:
        raise ValueError("public_product_identity")
    options = payload.get("options")
    if options is not None and (not isinstance(options,list) or len(options)>300):
        raise ValueError("public_product_options")
    result = {"nmID":int(nm)}
    for dest, key in {"title":"imt_name","vendorCode":"vendor_code","subject":"subj_name",
                      "parent":"subj_root_name","description":"description",
                      "updateAt":"update_date","createAt":"create_date"}.items():
        value = _clean(payload.get(key), _LONG_TEXT if dest=="description" else str)
        if value is not None: result[dest]=value
    result["characteristics"]=[]
    for item in options or []:
        if not isinstance(item,dict):continue
        name,value=_clean(item.get("name"),str),_clean(item.get("value"),str)
        if name and value:result["characteristics"].append({"name":name,"value":value})
    if not result.get("title"):raise ValueError("public_product_title")
    return result
