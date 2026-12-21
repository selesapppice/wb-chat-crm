import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import Account, ProductSnapshot, ReviewSnapshot
from app.seller_feedback_repository import upsert_fg_snapshot
from app.workspace_modules import get_workspace_db, router


Z, D = "zhelezoglo", "darashina"
START = datetime(2026, 12, 1, 21, tzinfo=timezone.utc)  # 2 December, 00:00 Moscow
DAY = {"period": "custom", "date_from": "2026-12-02", "date_to": "2026-12-02"}
PRODUCTS = "/api/analytics/products/fg"


@pytest.fixture
def local(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path/'period.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory.begin() as db:
        db.add_all([Account(id=k, name=k, token_env="TEST") for k in (Z, D)])
        db.flush()
        for cabinet, sku, name, category in [(Z, "101", "Чайник", "Кухня"), (D, "101", "Набор", "Посуда"),
                                             (Z, "102", "Лампа", None), (Z, "103", "Миксер", "Кухня")]:
            db.add(ProductSnapshot(account_id=cabinet, nm_id=sku, card_json=json.dumps(
                {"nm_id": sku, "subject": category, "title": name}, ensure_ascii=False)))
        # A -> B -> A within the Moscow day. The current snapshot later rises to C.
        for hours, f, g in [(-1, 9, 8), (0, 10, 9), (8, 11, 10), (23, 10, 9), (24, 50, 49)]:
            upsert_fg_snapshot(db, Z, "101", f, g, START + timedelta(hours=hours), 2, True,
                               counted_stars=[g, 0, 0, 0, 0] if hours == 23 else None)
        upsert_fg_snapshot(db, D, "101", 0, 0, START, 1, True)
        upsert_fg_snapshot(db, Z, "102", 20, 10, START - timedelta(seconds=1), 1, True)
        upsert_fg_snapshot(db, Z, "103", 3, 1, START + timedelta(hours=2), 1, False)

    def database():
        with factory() as db:
            yield db

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_workspace_db] = database
    with TestClient(app) as client:
        yield factory, client
    engine.dispose()


def test_full_counts_moscow_day_history_labels_and_coverage(local):
    _, client = local
    data = client.get(PRODUCTS, params=DAY).json()
    assert data["date_from"] == data["date_to"] == "2026-12-02"
    grouped = {(r["account_id"], r["nm_id"]): r for r in data["items"]}
    selected = grouped[Z, "101"]["full"]
    assert (selected["total_count"], selected["counted_count"], selected["counted_stars"]) == (10, 9, [9, 0, 0, 0, 0])
    assert selected["date"] == "2026-12-02" and datetime.fromisoformat(selected["observed_at"]) == START + timedelta(hours=23)
    assert grouped[D, "101"]["full"]["total_count"] == 0 and grouped[D, "101"]["full"]["counted_stars"] is None
    assert grouped[Z, "102"]["full"] is None and grouped[Z, "103"]["full"] is None
    assert data["totals"] == {"products": 4, "covered_products": 2, "total_count": 10, "counted_count": 9}
    filtered = client.get(PRODUCTS, params={**DAY, "account_id": Z, "q": "чаЙн", "page_size": 1}).json()
    assert (filtered["category_options"], filtered["total"], filtered["items"][0]["nm_id"]) == (["Кухня"], 1, "101")
    assert client.get(PRODUCTS, params={**DAY, "category_unknown": "true"}).json()["totals"]["total_count"] is None
    second = client.get(PRODUCTS, params={**DAY, "category": "кухня", "page_size": 1, "page": 2}).json()
    assert second["total"] == 2 and second["items"][0]["nm_id"] == "103" and second["totals"]["total_count"] == 10
    trend = "/api/workspace/seller-feedback-trend"
    detail = client.get(trend, params={"account_id": Z, "nm_id": "101", "date_to": "2026-12-02", "limit": 1}).json()
    assert detail["items"] == [selected] and detail["has_more"] is True
    assert client.get(trend, params={"account_id": Z, "nm_id": "101", "date_from": "2026-12-04"}).json()["items"] == []
    assert client.get(PRODUCTS, params={"account_id": Z, "period": "day", "anchor": "2026-12-03",
                                        "article": "101"}).json()["items"][0]["full"]["total_count"] == 50


def test_sample_uses_seller_publication_and_distinct_article_and_cabinet(local):
    factory, client = local

    def review(key, when, rating=4, *, cabinet=Z, article="101", rid=None, excluded=False, raw=None):
        blob = {"valuation": rating, "productInfo": {"wbArticle": article},
                "feedbackInfo": {"rid": rid or key, "excludeFromRating": excluded}} if raw is None else raw
        return ReviewSnapshot(account_id=cabinet, nm_id=article, feedback_id=key, rating=5, review_created_at=when,
                              last_seen_at=START + timedelta(days=3), raw_json=json.dumps(blob))

    with factory.begin() as db:
        db.add_all([
            review("boundary-in", START, 2), review("boundary-out", START + timedelta(days=1)),
            review("in-day", START + timedelta(days=1, microseconds=-1), 5, excluded=True),
            review("early", START - timedelta(microseconds=1)), review("undated", None),
            review("version-1", START + timedelta(minutes=5), rid="logical"),
            review("supplement", START + timedelta(days=1), rid="logical"),
            review("same-rid-other", START, 1, cabinet=D, rid="logical"),
            review("only-official", START, raw={"productDetails": {"productName": "Чайник"}, "productValuation": 5}),
            review("link-only", START, raw={"_f12_observation": {"source": "seller_internal_fetch",
                                                                  "parentFeedbackId": "parent"}}),
            review("conflict", START, raw={"valuation": 5, "productInfo": {"wbArticle": "999"}}),
            review("broken-article", START, article="unknown"),
            # The original explicit +03 offset corrects an older naive stored timestamp near midnight.
            review("legacy-offset", START + timedelta(days=1), raw={
                "createdDate": "2026-12-02T23:59:20+03:00", "valuation": 3, "productInfo": {"wbArticle": "101"}}),
            review("missing-local-sku", START, article=None, raw={"valuation": 1, "productInfo": {"wbArticle": "103"}}),
        ])
    day = client.get(PRODUCTS, params=DAY).json()
    by = {(r["account_id"],r["nm_id"]):r["sample"] for r in day["items"]}
    assert by[Z,"101"] == {"total_count": 3, "counted_count": 2, "counted_stars": [0,1,1,0,0], "undated_count": 0}
    assert by[D,"101"]["counted_stars"] == [1,0,0,0,0]
    assert by[Z,"103"]["total_count"] == 1
    assert client.get(PRODUCTS, params={**DAY,"article":"unknown"}).json()["items"] == []
    assert client.get(PRODUCTS, params={**DAY,"article_unknown":"true"}).json()["items"] == []
    exact = client.get(PRODUCTS, params={**DAY,"account_id":Z,"article":"103"}).json()["items"]
    assert len(exact) == 1 and exact[0]["sample"] == by[Z,"103"]
    all_dates = client.get(PRODUCTS, params={"account_id":Z,"article":"101"}).json()["items"][0]
    assert all_dates["sample"]["undated_count"] == 1 and all_dates["sample"]["total_count"] == 7
