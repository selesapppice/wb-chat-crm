import pytest
from app.return_workspace import seller_claim_price
from test_return_workspace import db as db, claim, detail

def test_claim_value_keeps_provenance_and_does_not_invent_order(db):
    db.add(claim("archive-money", {"price":1328,"currencyCode":"643"},
                 source="internal_archive", read_only=True))
    db.commit()
    item = detail(db, "archive-money")
    assert (item["amount"],item["currency"],item["amount_source"]) == (1328,"RUB","seller_claim")
    assert item["order"] is None
    assert item["read_only"]

@pytest.mark.parametrize("value,code,currency", [(124.51,"933","BYN"),(77.8,"933","BYN"),(10510,"051","AMD")])
def test_other_observed_claim_currencies(value,code,currency):
    assert seller_claim_price({"price":value,"currencyCode":code}) == (value,currency)

def test_observed_ruble_claim_value_is_not_minor_units():
    assert seller_claim_price({"price":1328,"currencyCode":"643"}) == (1328.0,"RUB")

@pytest.mark.parametrize("price", [None, True, False, 0, -1, "NaN", "Infinity", "", {}, []])
def test_invalid_or_placeholder_amount_is_unknown(price):
    assert seller_claim_price({"price":price,"currencyCode":"643"}) == (None,None)

@pytest.mark.parametrize("currency", [None, "", "398", "417", "RUB"])
def test_unverified_currency_is_not_assumed(currency):
    assert seller_claim_price({"price":1328,"currencyCode":currency}) == (None,None)
