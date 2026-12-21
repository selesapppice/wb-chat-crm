import json
from datetime import date, datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.case_services import _review_fields
from app.database import Base
from app.models import Account, ProductSnapshot, ReviewSnapshot
from app.review_answer_evidence import EVIDENCE_KEY
from app.workspace_modules import workspace_review_products, workspace_reviews


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for account in ("zhelezoglo", "darashina", "pobeda"):
            session.add(Account(id=account, name=account, token_env="TEST"))
        session.commit()
        yield session
    engine.dispose()


def review(feedback_id, nm_id, *, account="zhelezoglo", **fields):
    return ReviewSnapshot(account_id=account, feedback_id=feedback_id, nm_id=nm_id, **fields)


def test_product_lookup_is_scoped_and_uses_matching_review_counts(db):
    photo = "https://basket-01.wbbasket.ru/vol1/part2/3/images/big/1.webp"
    db.add_all([
        review("old", "123", rid="shared", rating=2, updated_at=datetime(2026, 12, 1),
               raw_json=json.dumps({"productInfo": {"name": "Чёрная чашка", "supplierArticle": "КР-10"}})),
        review("new", "123", rid="shared", rating=1, updated_at=datetime(2026, 12, 5),
               current_text="Треснула на 10% при нагреве"),
        review("same", "123", account="darashina", rating=1, raw_json="truncated"),
        review("no-article", None, rating=1),
        review("outside-workspace", "123", account="pobeda", rating=1),
        ProductSnapshot(account_id="zhelezoglo", nm_id="123", card_json=json.dumps({"photo_url": photo})),
        ProductSnapshot(account_id="darashina", nm_id="123", card_json=json.dumps({
            "title": "Светильник", "vendor_code": "Л-3", "photo_url": "https://evil.example/1.jpg",
        })),
        ProductSnapshot(account_id="darashina", nm_id="not-reviewed", card_json='{"title":"extra"}'),
    ])
    db.commit()
    products = workspace_review_products(db)
    assert products["total"] == 2
    by_account = {item["account_id"]: item for item in products["items"]}
    assert by_account["zhelezoglo"] == {
        "account_id": "zhelezoglo", "nm_id": "123", "review_count": 2, "product_name": "Чёрная чашка",
        "supplier_article": "КР-10", "photo_url": photo, "product_cover": None,  # URL is for another article
    }
    assert by_account["darashina"]["product_name"] == "Светильник"
    assert by_account["darashina"]["photo_url"] is None
    assert workspace_reviews(db)["total"] == 4  # unlinked review is still independently accessible
    for query in ("чЁрНаЯ", "кр-10", "10%"):
        params = dict(rating=1, q=query)
        filtered = workspace_review_products(db, **params)["items"]
        assert [(item["account_id"], item["review_count"]) for item in filtered] == [("zhelezoglo", 1)]
        right = workspace_reviews(db, account_id="zhelezoglo", nm_id="123", **params)
        assert [item["feedback_id"] for item in right["items"]] == ["new"]
    assert workspace_review_products(db, q="л-3")["items"] == [by_account["darashina"]]
    assert workspace_review_products(db, q="___%")["total"] == 0
    assert workspace_review_products(db, q="old")["items"][0]["review_count"] == 1
    with pytest.raises(HTTPException) as excluded:
        workspace_review_products(db, account_id="pobeda")
    assert excluded.value.status_code == 404


def test_confirmed_status_moscow_calendar_and_exact_feedback_link(db):
    day = date(2026, 12, 5)
    moscow_midnight = _review_fields({"id": "start", "createdDate": "2026-12-05T00:00:00+03:00"})["created_at"]
    assert moscow_midnight.isoformat() == "2026-12-04T21:00:00+00:00"
    db.add_all([
        review("start", "15", status_code="excluded", status_explicit=True,
               review_created_at=moscow_midnight),
        review("end", "15", status_code="visible", status_explicit=False,
               review_created_at=datetime(2026, 12, 5, 20, 59, 59, 999999)),
        review("previous", "15", review_created_at=datetime(2026, 12, 4, 20, 59, 59, 999999)),
        review("next", "15", review_created_at=datetime(2026, 12, 5, 21)),
        review("undated", "15", updated_at=datetime(2026, 12, 5, 12)),
        review("start", "15", account="darashina", status_code="visible", status_explicit=True),
    ])
    db.commit()
    params = dict(account_id="zhelezoglo", date_from=day, date_to=day)
    result = workspace_reviews(db, **params)
    assert {item["feedback_id"] for item in result["items"]} == {"start", "end"}
    for status, ids in (("visible", []), ("excluded", ["start"]), ("unknown", ["end"])):
        reviews = workspace_reviews(db, **params, status=status)
        assert [item["feedback_id"] for item in reviews["items"]] == ids
        products = workspace_review_products(db, **params, status=status)
        assert sum(item["review_count"] for item in products["items"]) == len(ids)
        assert {item["value"] for item in products["status_options"]} == {"excluded", "unknown"}
        assert products["status_options"] == reviews["status_options"]
    focused = workspace_reviews(db, **params, feedback_id=" undated ", status="excluded", q="n/a", page=7)
    assert focused["page"] == focused["page_size"] == focused["total"] == 1
    assert focused["items"][0]["created_at"] is None
    with pytest.raises(HTTPException) as out_of_order:
        workspace_review_products(db, date_from=day, date_to=date(2026, 12, 4))
    assert out_of_order.value.status_code == 422


def test_answer_filter_matches_badges_before_paging_and_product_counts(db):
    db.add_all([
        review("old-reply", "15", seller_answer_text="Прежний ответ", rating=5, raw_json=json.dumps({
            EVIDENCE_KEY: {"state": "unanswered", "source": "official"},
        })),
        review("other", "15", rating=5, raw_json='{"isAnswered":false}'),
        review("confirmed", "15", rating=5, raw_json=json.dumps({
            "isAnswered": True, "productInfo": {"name": "Паровой утюг"},
        })),
        review("stars", "16", rating=5, raw_json=json.dumps({
            "_official_source": "wb_feedback_api", "productValuation": 5, "text": "", "pros": "", "cons": "",
            "photoLinks": [], "video": None, "bables": [], "answer": None,
        })),
        review("uncertain", "16", raw_json="truncated"),
        review("other-account", "15", account="darashina", raw_json='{"isAnswered":false}'),
    ])
    db.commit()
    scope = {"account_id": "zhelezoglo"}
    expected = {"answered": {"confirmed"}, "unanswered": {"old-reply", "other"},
                "rating_only": {"stars"}, "unknown": {"uncertain"}}
    for state, ids in expected.items():
        rows = workspace_reviews(db, **scope, answer_state=state)
        assert rows["total"] == len(ids)
        assert {item["feedback_id"] for item in rows["items"]} == ids
        assert all(item["answer_state"] == state for item in rows["items"])
        products = workspace_review_products(db, **scope, answer_state=state)
        assert products["total"] == 1 and products["items"][0]["review_count"] == len(ids)
    filters = dict(q="УТЮГ", answer_state="unanswered", rating=5, page_size=1)
    assert workspace_review_products(db, **filters)["items"][0]["review_count"] == 2
    pages = [workspace_reviews(db, **filters, page=i) for i in (1, 2)]
    assert all(p["total"] == p["pages"] == 2 for p in pages)
    assert {p["items"][0]["feedback_id"] for p in pages} == expected["unanswered"]
    assert workspace_reviews(db, **scope, **filters, feedback_id="confirmed")["total"] == 1
    for handler in (workspace_reviews, workspace_review_products):
        with pytest.raises(HTTPException) as invalid:
            handler(db, answer_state="invalid")
        assert invalid.value.status_code == 422


def test_count_and_deep_sql_pagination_load_only_the_requested_review(db):
    stamp = datetime(2026, 12, 5, 12)
    db.add_all(review(f"feedback-{i}", str(i), updated_at=stamp, raw_json="{}") for i in range(1207))
    db.commit()
    db.expunge_all()
    loaded = []

    @event.listens_for(db, "loaded_as_persistent")
    def observe_loaded(session, row):
        if isinstance(row, ReviewSnapshot):
            loaded.append(row.feedback_id)

    result = workspace_reviews(db, page=1207, page_size=1)
    assert result["total"] == result["pages"] == 1207
    assert result["has_more"] is False
    assert result["items"][0]["feedback_id"] == "feedback-0"
    assert loaded == ["feedback-0"]
    products = workspace_review_products(db, page=1207, page_size=1)
    assert products["total"] == 1207 and products["shown"] == 1 and not products["has_more"]
    assert loaded == ["feedback-0"]
    assert workspace_reviews(db, page=1208, page_size=1)["items"] == []


@pytest.mark.parametrize("photo", [
    "https://basket-01.wbbasket.ru:bad/vol1/a.jpg", "https://[bad", "https://example.com/vol1/a.jpg",
    "https://basket-01.wbbasket.ru/vol1/a.jpg?token=private", "https://basket-01.wbbasket.ru/vol1/../a.jpg",
])
def test_malformed_cached_photos_do_not_break_catalog_or_leak_urls(db, photo):
    db.add_all([review("with-card", "12"), ProductSnapshot(
        account_id="zhelezoglo", nm_id="12", card_json=json.dumps({"title": "Товар не определён", "photo_url": photo}),
    )])
    db.commit()
    product = workspace_review_products(db)["items"][0]
    assert product["product_name"] is None and product["photo_url"] is None
