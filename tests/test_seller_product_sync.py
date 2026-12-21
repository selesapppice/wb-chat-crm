import asyncio
from types import SimpleNamespace

import pytest
from app import seller_product_sync as sync


class Tables:
    def __init__(self, *bodies):
        self.responses = iter(bodies)
        self.queries = []
        self.disposed = 0

    async def post(self, url, *, data, headers, max_redirects, timeout):
        assert max_redirects == 0 and url in (sync.CATALOG_URL, sync.PRICES_URL, sync.BASKET_URL)
        self.queries.append(data)
        async def dispose():
            self.disposed += 1
        async def json():
            return next(self.responses)
        return SimpleNamespace(ok=True, json=json, dispose=dispose)


def run(tables, kind="catalog", allowed=(True,) * 8):
    checks = iter(allowed)
    async def verify():
        return next(checks)
    return asyncio.run(sync.read_table(SimpleNamespace(request=tables), {}, verify, kind, {"12", "13"}, pause=0))


def test_table_cursor_only_follow_expected_keys():
    tables = Tables({"data": {"cards": [{"nmID": 12}, {"nmID": 14}],
                               "cursor": {"next": True, "value": "2026-10-01", "nmID": 14, "ignore": "x"}}},
                    {"data": {"cards": [{"nmID": 13}]}})
    assert run(tables) == [{"nmID": 12}, {"nmID": 13}]
    assert tables.queries[1]["cursor"] == {"n": 100, "nmID": 14, "value": "2026-10-01"}
    assert tables.disposed == 2


def test_price_table_offset_and_scope(monkeypatch):
    monkeypatch.setattr(sync, "LIMIT", 2)
    tables = Tables({"data": {"listGoods": [{"nmID": 12}, {"nmID": 15}]}},
                    {"data": {"listGoods": [{"nmID": 13}]}})
    assert run(tables, "prices") == [{"nmID": 12}, {"nmID": 13}]
    assert [row["offset"] for row in tables.queries] == [0, 2]
    assert tables.disposed == 2


def test_basket_can_fill_missing_card_without_assuming_active_offer():
    t = Tables({"data": {"cards": [{"nmID": 12, "totalStock": 0, "size": [{"sizeID": 32}],
                                      "brandName": "B", "colorNames": ["grey"], "ignore": "x"}],
                         "cursor": {"next": False}}})
    row, = run(t, "basket")
    assert row["inBasket"] and row["brand"] == "B" and row["stocks"] == 0
    assert row["sizes"] == [{"sizeID": 32}] and "ignore" not in row
    assert t.queries[0]["sort"]["sortColumn"] == "updateAt"


def test_supplier_changed_and_malformed_data_fail_closed():
    t = Tables({"data": {"cards": [{"nmID": 12}]}})
    with pytest.raises(ValueError, match="supplier_changed"):
        run(t, allowed=[True, False])
    assert t.disposed == 1
    with pytest.raises(ValueError, match="schema"):
        run(Tables({"data": {"cards": "invalid"}}))
    first = {"data": {"cards": [{"nmID": 12}], "cursor": {"next": True, "nmID": 12, "value": "v"}}}
    with pytest.raises(ValueError, match="pagination"):
        run(Tables(first, first))
