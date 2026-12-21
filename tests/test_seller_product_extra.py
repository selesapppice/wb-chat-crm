"""Observed Seller fields: decimals, review codes, documents, promotions and public gallery."""
import json
from tests.test_seller_product_details import db as db, put, CATALOG, PRICES
from app.seller_product_details import seller_product_for
from app.models import SellerProductDetail


def test_observed_extra_fields_are_kept_without_secrets(db):
    catalog = dict(CATALOG, meta={"ratingData": {
        "rating": 5.3, "isCardRated": True,
        "errors": [{"field": "title", "details": ["MessageBrandDuplicated"]},
                   {"field": "characteristics", "details": ["MessageMissingCharcs", "MessageNeedKiz"]},
                   {"field": "image", "details": ["MessageNotEnoughImgs"],
                    "image_details": [{"file": "https://private.invalid/?token=PRIVATE", "messages": ["CodeWB"]}]}]}},
        documents={"overallVerdict": {"isFullyChecked": False, "reason": "", "status": 3},
                   "items": [{"id": "PRIVATE", "type": 2, "isVirtual": False, "createdAt": "2026-12-01",
                              "verdict": {"verified": False, "status": 7, "reason": "CodeWB"}}]},
        certificate={"status": "other", "url": "https://private.invalid/?token=PRIVATE"})
    assert put(db, catalog) == 1
    facts = seller_product_for(db, "test", 123)["catalog"]
    assert facts["meta"]["ratingData"]["rating"] == 5.3
    assert facts["documents"]["overallVerdict"]["isFullyChecked"] is False
    assert facts["documents"]["items"][0]["verdict"]["status"] == 7
    stored = db.get(SellerProductDetail, ("test", "123", "catalog")).facts_json
    assert "PRIVATE" not in stored and "private.invalid" not in stored
    prices = dict(PRICES, autoDiscountLock={"locked": False},
                  quarantine={"applied": False, "hardLimit": 2000, "softLimit": 2666.67,
                              "hardPercent": 50, "softPercent": 33.33},
                  promotions=[{"id": 5, "name": "Акция", "type": "auto-promo", "endDate": "2026-12-15T20:59:59Z",
                               "entryPrice": 3169, "planPrice": 3168, "advantages": ["Баннер на сайте"],
                               "actionUrl": "https://private.invalid/?secret=PRIVATE"}])
    assert put(db, prices, kind="prices") == 1
    p = seller_product_for(db, "test", 123)["prices"]
    assert p["quarantine"]["softLimit"] == 2666.67 and p["autoDiscountLock"]["locked"] is False
    assert p["promotions"][0]["entryPrice"] == 3169
    assert "PRIVATE" not in json.dumps(p)


def test_gallery_is_public_scoped_and_rechecked_on_read(db):
    url = "https://basket-01.wbbasket.ru/vol0/part0/123/images/big/1.webp"
    values = [url, url, url.replace("123", "124"), url + "?token=PRIVATE",
              url.replace("https:", "http:"), url.replace("basket-01.", "basket-01.evil."),
              url.replace("https://", "https://user:PRIVATE@"), "//basket-01.wbbasket.ru/vol0/part0/123/images/big/2.webp"]
    row = dict(CATALOG, mediaFiles={str(i): {"value": value, "mimeType": "image/webp"}
                                    for i, value in enumerate(values)})
    row["mediaFiles"]["video"] = {"mimeType": "video/mp4", "value": "https://private.invalid/PRIVATE"}
    assert put(db, row) == 1
    expected = [url, url.replace("/1.webp", "/2.webp")]
    assert seller_product_for(db, "test", 123)["catalog"]["productImages"] == expected
    stored = db.get(SellerProductDetail, ("test", "123", "catalog"))
    assert "PRIVATE" not in stored.facts_json
    raw = json.loads(stored.facts_json)
    raw["productImages"] += ["https://evil.invalid/image.jpg", url.replace("123", "124")]
    stored.facts_json = json.dumps(raw)
    assert seller_product_for(db, "test", 123)["catalog"]["productImages"] == expected
