"""Read only the two Seller tables observed in the Железогло product and price screens."""
import asyncio
from datetime import datetime, timezone

from sqlalchemy import select

from .account_registry import expected_supplier_id
from .models import Account, Chat
from .seller_product_details import _article, save_product_details

CATALOG_URL = "https://seller-content.wildberries.ru/ns/viewer/content-card/viewer/tableListv6"
PRICES_URL = "https://discounts-prices.wildberries.ru/ns/dp-api/discounts-prices/suppliers/api/v1/list/goods/filter"
BASKET_URL = "https://seller-content.wildberries.ru/ns/viewer/content-card/viewer/basketListv4"
LIMIT = 100


def _basket_row(row):
    # Normalise names only. A basket entry is not a current offer.
    return {**{k: row.get(k) for k in ("nmID", "imtID", "title", "vendorCode", "updateAt", "hasPaidOptions", "discount")},
            "brand": row.get("brandName"), "subject": row.get("subjectName"), "colors": row.get("colorNames"),
            "sizes": row.get("size"), "stocks": row.get("totalStock"), "inBasket": True,
            "meta": {k: row.get(k) for k in ("ratingData", "hasCutoutPhoto", "dimensionsWarning",
                "hasDimensionDeviation", "tnvedWarning", "needKiz", "needUIN", "noWeightBruttoWarning",
                "hasWeightBruttoDeviation", "richModerationFail")}}


async def read_table(context, headers, verify, kind, wanted, *, pause=1.5):
    if kind not in ("catalog", "basket", "prices"):
        raise ValueError("unknown_table")
    basket = kind == "basket"
    catalog = kind != "prices"
    url = BASKET_URL if basket else CATALOG_URL if catalog else PRICES_URL
    cursor = {"n": 20 if basket else LIMIT}
    result, seen = [], set()
    for page in range(30):
        if page:
            await asyncio.sleep(pause)
        if not await verify():
            raise ValueError("supplier_changed")
        query = ({"sort": [{"columnID": 11, "order": "desc"}],
                  "filter": {"search": "", "paidOptions": {}}, "cursor": cursor} if catalog else
                 {"limit": LIMIT, "offset": LIMIT * page, "facets": [], "filterWithoutPrice": False,
                  "filterWithLeftovers": False, "filterWithoutCompetitivePrice": False, "sort": "price", "sortOrder": 0})
        if basket:
            query = {"sort": {"searchValue": "", "sortColumn": "updateAt", "ascending": False}, "cursor": cursor}
        response = await context.request.post(url, data=query, headers=headers, max_redirects=0, timeout=30000)
        try:
            if not response.ok:
                raise RuntimeError(f"seller_http_{response.status}")
            body = await response.json()
        finally:
            await response.dispose()
        if not await verify():
            raise ValueError("supplier_changed")
        data = body.get("data") if isinstance(body, dict) else None
        rows = data.get("cards" if catalog else "listGoods") if isinstance(data, dict) else None
        if not isinstance(rows, list) or body.get("error") or len(rows) > LIMIT:
            raise ValueError("seller_table_schema")
        keys = [_article(row.get("nmID")) if isinstance(row, dict) else None for row in rows]
        if None in keys or (keys and not set(keys).difference(seen)):
            raise ValueError("seller_table_pagination")
        seen.update(keys)
        result.extend(_basket_row(row) if basket else row for key, row in zip(keys, rows) if key in wanted)
        if not rows or wanted <= seen:
            break
        if catalog:
            info = data.get("cursor")
            if not isinstance(info, dict) or type(info.get("next")) is not bool:
                raise ValueError("seller_cursor_schema")
            if not info["next"]:
                break
            if basket:
                value = info.get("updatedAt")
                if not isinstance(value, str) or not 0 < len(value) <= 128:
                    raise ValueError("seller_cursor_schema")
                cursor = {"n": 20, "updatedAt": value}
                continue
            value, nm = info.get("value"), info.get("nmID")
            if not isinstance(value, str) or not 0 < len(value) <= 128 or _article(nm) not in keys:
                raise ValueError("seller_cursor_schema")
            cursor = {"n": LIMIT, "value": value, "nmID": int(nm)}
        elif len(rows) < LIMIT:
            break
    else:
        raise ValueError("seller_table_page_limit")
    return result


async def sync_product_details(context, headers, verify, supplier_id, sessions, *, pause=1.5):
    account = "zhelezoglo"
    with sessions() as db:
        if not supplier_id or expected_supplier_id(db, account) != supplier_id or not db.get(Account, account).enabled:
            raise ValueError("seller_product_account_mismatch")
        wanted = {_article(n) for n in db.scalars(select(Chat.article).where(
            Chat.account_id == account, Chat.is_demo.is_(False)).distinct())} - {None}
    counts = {}
    if not wanted:
        return {"catalog": 0, "prices": 0, "detail": 0}
    for kind in ("catalog", "prices"):
        rows = await read_table(context, headers, verify, kind, wanted, pause=pause)
        if kind == "catalog":
            remaining = wanted - {_article(r["nmID"]) for r in rows}
            if remaining:
                rows.extend(await read_table(context, headers, verify, "basket", remaining, pause=pause))
        if not await verify():
            raise ValueError("supplier_changed")
        with sessions() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            counts[kind] = save_product_details(db, account, supplier_id, wanted, kind, rows, datetime.now(timezone.utc))
            db.commit()
        print("seller_table", kind, "saved", counts[kind], "requested", len(wanted), flush=True)
    from .seller_full_product import sync_full_details
    counts["detail"] = await sync_full_details(context, headers, verify, supplier_id, sessions, pause=pause)
    return counts
