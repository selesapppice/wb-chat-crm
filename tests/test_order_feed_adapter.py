from app.adspower_capture import ORDER_FEED_PATH, _source_key
from app.order_feed_adapter import project_order_feed


def test_order_feed_classification_requires_exact_host_path_and_method():
    response = {"data": {"orders": []}}
    assert _source_key("seller-content.wildberries.ru", ORDER_FEED_PATH, "POST", response, {}, set()) == "order_feed_internal"
    assert _source_key("seller.wildberries.ru", ORDER_FEED_PATH, "POST", response, {}, set()) == "discovery"
    assert _source_key("seller-content.wildberries.ru", ORDER_FEED_PATH, "GET", response, {}, set()) == "discovery"
    assert _source_key("seller-content.wildberries.ru", ORDER_FEED_PATH + "/extra", "POST", response, {}, set()) == "discovery"


def test_projection_keeps_only_vetted_order_and_product_fields():
    response = {"data": {"orders": [{
        "order": {
            "id": "feed-1", "status": "buyout", "created": "2026-12-01T10:00:00Z",
            "updated": "2026-12-02T10:00:00Z", "isMp": True, "isB2b": False,
            "price": {"seller": 1234}, "warehouse": {"title": "Warehouse"},
            "deliveryTime": {"days": 2, "hours": 3},
            "destination": {"title": "PRIVATE DESTINATION"}, "stickerID": "PRIVATE STICKER",
        },
        "product": {"id": 123, "name": "Test product", "vendorCode": "SKU-1",
                    "brandName": "Test brand", "subjectName": "Test category",
                    "feedbackRating": 4.8, "productRating": 9.5,
                    "photoURL": "https://example.test/image?token=PRIVATE_TOKEN"},
    }], "pageInfo": {"cursor": "PRIVATE CURSOR"}}}
    result = project_order_feed(response)
    assert result["has_more"] is True
    assert result["orders"][0]["feed_order_id"] == "feed-1"
    assert result["orders"][0]["status_raw"] == "buyout"
    assert result["orders"][0]["seller_price_raw"] == 1234.0
    assert result["orders"][0]["product_id_raw"] == "123"
    assert result["orders"][0]["feedback_rating_raw"] == 4.8
    assert result["orders"][0]["product_rating_raw"] == 9.5
    assert result["orders"][0]["product_photo_url"] is None
    assert "PRIVATE" not in str(result)
    assert "nm_id" not in result["orders"][0]
    assert "price_rub" not in result["orders"][0]


def test_projection_ignores_invalid_rows_and_nonfinite_price():
    result = project_order_feed({"data": {"orders": [
        {"order": {"id": "", "price": {"seller": 1}}},
        {"order": {"id": "feed-2", "price": {"seller": float("nan")},
                   "deliveryTime": {"days": -1, "hours": True}}},
    ]}})
    assert len(result["orders"]) == 1
    row = result["orders"][0]
    assert row["seller_price_raw"] is None
    assert row["delivery_days"] is None
    assert row["delivery_hours"] is None


def test_product_photo_keeps_only_public_wb_image_without_query():
    payload = {"data": {"orders": [
        {"order": {"id": "a"}, "product": {"photoURL": "https://basket-28.wbbasket.ru/vol1/part2/3/images/big/1.webp"}},
        {"order": {"id": "b"}, "product": {"photoURL": "https://basket-28.wbbasket.ru/vol1/part2/3/images/big/1.webp?token=secret"}},
    ]}}
    orders = project_order_feed(payload)["orders"]
    assert orders[0]["product_photo_url"] == "https://basket-28.wbbasket.ru/vol1/part2/3/images/big/1.webp"
    assert orders[1]["product_photo_url"] is None
