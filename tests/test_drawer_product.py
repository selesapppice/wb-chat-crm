"""Product drawer facts from WB. No live cabinet or database required."""

import json

import pytest

from app.wb_product_client import normalise_card, normalise_price


def _price(sizes, **fields):
    good = {"nmID": 123, "sizes": sizes, **fields}
    return normalise_price({"data": {"listGoods": [good]}}, 123)


@pytest.mark.parametrize("code", [None, "", " ", "₽", False, "ruble", {}, 999])
def test_never_invent_rubles_for_an_unknown_currency(code):
    price = _price([{"price": 2500}], currencyIsoCode4217=code)
    assert price["price"] == 2500
    assert price["currency"] is None and price["currency_confirmed"] is False


@pytest.mark.parametrize(("code", "expected"), [(" rub ", "RUB"), ("BYN", "BYN"), (398, "KZT")])
def test_explicit_price_currency(code, expected):
    price = _price([{"price": "121,25"}], currencyIsoCode4217=code)
    assert price["currency"] == expected and price["currency_confirmed"] is True
    assert price["price"] == 121.25


def test_prices_use_all_sizes_and_reject_impossible_numbers():
    sizes = [{"sizeID": i, "price": 500} for i in range(1, 21)]
    sizes.extend([{"price": -1, "discountedPrice": "NaN", "clubDiscountedPrice": float("inf")},
                  {"techSizeName": "XL", "price": 400, "discountedPrice": 350, "clubDiscountedPrice": 300}])
    price = _price(sizes, discount=101, clubDiscount=-5)
    assert price["sizes"][-1]["name"] == "XL"
    assert (price["price"], price["discounted_price"], price["club_price"]) == (400, 350, 300)
    assert price["discount"] is None and price["club_discount"] is None
    json.dumps(price, allow_nan=False)


def test_empty_response_is_not_a_price_observation():
    assert _price([{"price": False}, {"price": -3}, {"price": "NaN"}]) is None


def test_real_name_and_photo_can_follow_empty_entries():
    raw = {"nmID": 123, "title": " Товар не определён ", "productName": " Лампа ",
           "subjectName": "Освещение", "vendorCode": " ", "supplierArticle": "A-123",
           "photos": [None, {"big": "javascript:bad"}, {"square": "//example.test/1.webp"}],
           "dimensions": {"weightBrutto": None, "weight": "1,2", "length": -4},
           "characteristics": [{}] * 12 + [{"name": "Цвет", "value": [None, " Белый ", {}]}]}
    card = normalise_card({"cards": [raw]}, 123)
    assert card["title"] == "Лампа" and card["vendor_code"] == "A-123"
    assert card["photo_url"] == "https://example.test/1.webp"
    assert card["dimensions"]["weight"] == 1.2 and card["dimensions"]["length"] is None
    assert card["characteristics"] == [{"name": "Цвет", "value": "Белый"}]
    del raw["productName"]
    assert normalise_card({"cards": [raw]}, 123)["title"] is None
    assert normalise_card({"cards": [raw]}, 124) is None
