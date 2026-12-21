"""The full product editor's observed read-only getImt request."""
import asyncio
import json
from datetime import datetime, timezone
from sqlalchemy import select
from .account_registry import expected_supplier_id
from .models import Account, Chat, SellerProductDetail
from .seller_product_details import _article, _clean, _NUMBER, save_product_details

FULL_PRODUCT_URL = "https://seller-content.wildberries.ru/ns/viewer/content-card/viewer/getImt"


def full_product_rows(payload, requested):
    requested = _article(requested)
    data = payload.get("data") if isinstance(payload, dict) and payload.get("error") is False else None
    if not requested or not isinstance(data, dict):
        raise ValueError("seller_full_schema")
    variants = data.get("variants")
    if not isinstance(variants, list) or not 1 <= len(variants) <= 100:
        raise ValueError("seller_full_variants")
    ids = [_article(v.get("nmID")) if isinstance(v, dict) else None for v in variants]
    if (None in ids or len(ids) != len(set(ids)) or requested not in ids
            or any(type(v["nmID"]) is not int for v in variants) or type(data.get("imtID")) is not int
            or not _article(data.get("imtID"))):
        raise ValueError("seller_full_identity")
    subject = data.get("subjectInfo") or {}
    if not isinstance(subject, dict):
        raise ValueError("seller_full_subject")
    rows = []
    for raw in variants:
        brand = raw.get("brand")
        characteristics = []
        fields = raw.get("characteristics")
        if fields is not None and not isinstance(fields, list):
            raise ValueError("seller_full_characteristics")
        for field in (fields or [])[:300]:
            if not isinstance(field, dict):
                continue
            name = _clean(field.get("type"), str)
            value = field.get("value")
            values = value if isinstance(value, list) else [value]
            parts = []
            for part in values[:100]:
                text = _clean(part, str) if isinstance(part, str) else _clean(part, _NUMBER)
                if text is not None and text != "":
                    parts.append(str(text))
            if name and parts:
                characteristics.append({"name": name, "value": ", ".join(parts)})
        row = {**raw, "imtID": data["imtID"], "brand": brand.get("title") if isinstance(brand, dict) else None,
               "subject": subject.get("subject"), "parent": subject.get("parent"),
               "brandInfo": brand if isinstance(brand, dict) else None,
               "isRegionalSizes": data.get("isRegionalSizes"),
               "characteristics": characteristics}
        rows.append(row)
    return rows


async def sync_full_details(context, headers, verify, supplier_id, sessions, *, pause=1.5):
    account = "zhelezoglo"
    with sessions() as db:
        profile = db.get(Account, account)
        if not profile or not profile.enabled or not supplier_id or expected_supplier_id(db, account) != supplier_id:
            raise ValueError("seller_product_account_mismatch")
        wanted = {_article(n) for n in db.scalars(select(Chat.article).where(
            Chat.account_id == account, Chat.is_demo.is_(False)).distinct())} - {None}
        catalog = db.scalars(select(SellerProductDetail).where(
            SellerProductDetail.account_id == account, SellerProductDetail.kind == "catalog")).all()
        eligible = set()
        for row in catalog:
            try:
                facts = json.loads(row.facts_json)
                if row.nm_id in wanted and str(facts.get("nmID")) == row.nm_id and not facts.get("inBasket"):
                    eligible.add(row.nm_id)
            except (TypeError, ValueError):
                continue
    seen, saved = set(), 0
    for nm in sorted(eligible, key=int):
        if nm in seen:
            continue
        if seen:
            await asyncio.sleep(pause)
        if not await verify():
            raise ValueError("supplier_changed")
        response = await context.request.post(FULL_PRODUCT_URL, data={"nmID": int(nm)},
                                              headers=headers, max_redirects=0, timeout=30000)
        try:
            if not response.ok:
                raise RuntimeError(f"seller_http_{response.status}")
            content = await response.body()
            if len(content) > 2_000_000:
                raise ValueError("seller_full_size")
            rows = full_product_rows(json.loads(content), nm)
        finally:
            await response.dispose()
        if not await verify():
            raise ValueError("supplier_changed")
        with sessions() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            saved += save_product_details(db, account, supplier_id, wanted, "detail", rows, datetime.now(timezone.utc))
            db.commit()
        seen.update(str(row["nmID"]) for row in rows)
    print("seller_full_details", "saved", saved, "eligible", len(eligible), flush=True)
    return saved
