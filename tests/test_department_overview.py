import json
from datetime import date, datetime
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.analytics_overview import Window, overview, overview_records, overview_window
from app.case_services import review_status_details
from app.database import Base
from app.models import Account, OfficialOrderFeedSnapshot, OrderFeedSnapshot, ReturnSnapshot, ReviewSnapshot
from app.question_repository import QuestionSnapshot
from app.workspace_modules import workspace_orders


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for key in ("zhelezoglo", "darashina"):
            session.add(Account(id=key, name=key, token_env="TEST"))
        session.flush()
        yield session


def test_review_publication_dates_answers_and_complaints(db):
    a, b = "zhelezoglo", "darashina"
    for cabinet, source_id, rating, complaint, state, created in [
        (a, "same", 1, "approved", "excluded", "2026-03-31T21:00:00"),
        (a, "other", 5, "review", "temporarily_hidden", "2026-04-01T10:00:00"),
        (b, "same", 3, "rejected", "deleted_by_user", "2026-04-01T20:59:59"),
        (b, "early", 4, "unknown", "visible", "2026-03-31T20:59:59"),
        (b, "undated", 2, "invalid_new_status", "other", None),
    ]:
        raw = {"productInfo": {"nmId": "123"}, "supplierComplaints": {"feedbackComplaint": {"status": complaint}}}
        db.add(ReviewSnapshot(account_id=cabinet, feedback_id=source_id, nm_id="123", rating=rating,
                              seller_answer_text="Ответ" if source_id == "other" else None, status_explicit=True,
                              status_code=state, raw_json=json.dumps(raw), review_created_at=datetime.fromisoformat(created) if created else None))
    db.add_all([QuestionSnapshot(account_id=a, question_id="a", is_answered=True, question_created_at=datetime(2026,4,1)),
                QuestionSnapshot(account_id=b, question_id="a", is_answered=False, question_created_at=datetime(2026,4,1))])
    db.commit()
    span = overview_window("day", date(2026,4,1))
    result = overview(db, [a,b], span)
    v = result["values"]
    assert (v["reviews"], v["average"], v["review_unknown"], v["answer_pct"]) == (3,3,2,33.3)
    assert (v["removed"], v["hidden"], v["stars_1"], v["questions"], v["question_pct"]) == (1,1,1,2,50)
    assert (v["complaints"], v["complaint_pending"], v["approval_pct"]) == (3,1,50)
    assert result["undated"]["reviews"] == 1
    assert result["timeline"] == [{"date": date(2026,4,1), "values": v}]
    assert overview(db,[a],span)["values"]["approval_pct"] == 100
    assert overview(db,[a,b],Window(None,None))["values"]["complaint_other"] == 1
    assert overview(db,[a],Window(date(2001,1,1),date(2001,1,1)))["values"]["average"] is None
    records = overview_records(db,[a,b],span,"approval_pct",1,1)
    assert records["total"] == 1 and parse_qs(urlsplit(records["items"][0]["href"]).query) == {
        "section":["reviews"],"account_id":[a],"feedback_id":["same"]}
    assert review_status_details({"status":"unpublished"})["code"] == "unpublished"
    with pytest.raises(HTTPException):
        overview_records(db,[a],span,"invalid",1,2)


def test_claim_cohort_is_defined_by_order_date_and_identity(db, two_synthetic_accounts):
    a, b = "zhelezoglo", "darashina"
    for cabinet, srid, stamp in [(a,"S_1","2026-10-01"),(a,"S%1","2026-10-01"),(a,"old","2026-09-11"),(b,"S_1","2026-10-01")]:
        db.add(OfficialOrderFeedSnapshot(account_id=cabinet, srid=srid, nm_id="1", created_at_wb=stamp))
    db.add(OrderFeedSnapshot(account_id=a, feed_order_id="S_1"))
    for rid, num, stamp, article, status in [("S_1","1","2026-10-05","1",2),("S_1","2","2026-11-02","1",1),
                                              ("old","3","2026-10-03","1",0),("S%1","4","2026-10-04","2",88)]:
        raw = {"id":num, "srid":rid, "nm_id":article, "dt":stamp, "status":status}
        db.add(ReturnSnapshot(account_id=a, request_number=num, rid=rid, source="official", raw_json=json.dumps(raw)))
    db.commit()
    span = overview_window("month",date(2026,10,9))
    v = overview(db,[a,b],span)["values"]
    assert (v["claims"],v["claim_approved"],v["claim_rejected"],v["claim_no_decision"]) == (3,1,0,2)
    assert (v["orders"],v["orders_with_claim"],v["orders_claim_pct"]) == (3,1,33.3)
    from app.models import OrderSnapshot
    from app.product_analytics import product_analytics

    # Neither the duplicated chat evidence nor a chat-only order belongs in the denominator.
    db.add_all([OrderSnapshot(account_id=a, rid=rid, nm_id="1") for rid in ("S_1", "chat-only")])
    db.flush()
    kwargs = dict(period="custom", date_from=span.start, date_to=span.end, source_kind="order", page=1, page_size=10)
    products = product_analytics(db, **kwargs)
    for row in (products["totals"], products["by_day"][0]):
        assert all(row[key] == v[key] for key in ("orders", "orders_with_claim", "orders_claim_pct"))
        assert row["return_rate_pct"] is None
    for group in ("by_account", "by_category", "by_product"):
        assert {r["account_id"]: (r["orders"], r["orders_claim_pct"]) for r in products[group] if r["orders"]} == {
            a: (2, 50.0), b: (1, 0.0)}
    assert any(r["article"] == "2" and r["orders_claim_pct"] is None for r in products["by_product"])
    assert products["totals"]["claims_by_order_link"] == {"feed": 2, "chat": 0, "unconfirmed": 1}
    records = products["sources"]["items"]
    assert len(records) == 3
    assert [(r["account_id"], r["srid"]) for r in records if r["has_claim"]] == [(a, "S_1")]
    assert all(parse_qs(urlsplit(r["href"]).query) == {
        "account_id": [r["account_id"]], "section": ["orders"], "srid": [r["srid"]]} for r in records)
    missing = product_analytics(db, article="not-a-product", **kwargs)
    assert missing["totals"]["orders_claim_pct"] is None and missing["sources"]["total"] == 0
    link = overview_records(db,[a,b],span,"orders_claim_pct",1,20)["items"][0]["href"]
    assert parse_qs(urlsplit(link).query) == {"section":["orders"],"account_id":[a],"srid":["S_1"]}
    exact = workspace_orders(db=db, account_id=a, srid="S_1", q="", page=1,page_size=30)
    assert exact["feed_total"] == 0 and [x["srid"] for x in exact["official_items"]] == ["S_1"]
