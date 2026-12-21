from datetime import date, datetime
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.main import app
from app.models import (Account, Chat, ManagerReport, ManagerReportOperation, NegativeReviewClassification,
                        ProductSnapshot, ReturnSnapshot, ReviewRatingAssessment, ReviewSnapshot)
from app.reporting import get_report_db


@pytest.fixture
def api(monkeypatch, two_synthetic_accounts, sign_in_pilot):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        for account, name in (("zhelezoglo", "Ж"), ("darashina", "Д")):
            db.add(Account(id=account, name=name, token_env="TEST"))
        db.add_all([
            Chat(id=1, wb_chat_id="buyer", account_id="zhelezoglo", article="100"),
            Chat(id=2, wb_chat_id="buyer", account_id="darashina", article="100"),
            Chat(id=3, wb_chat_id="second", account_id="zhelezoglo", article="100"),
            ProductSnapshot(account_id="zhelezoglo", nm_id="100", card_json='{"subject":"Техника","title":"Чайник"}'),
            ProductSnapshot(account_id="darashina", nm_id="100", card_json='{"subject":"Дом","title":"Ваза"}'),
            ReviewSnapshot(id=10, account_id="zhelezoglo", nm_id="100", feedback_id="same", rating=4,
                           review_created_at=datetime(2026, 11, 1)),
            ReviewSnapshot(id=11, account_id="darashina", nm_id="100", feedback_id="same", rating=2,
                           review_created_at=datetime(2026, 12, 4, 22)),
            ReviewSnapshot(id=12, account_id="zhelezoglo", feedback_id="undated", rating=2),
            ReviewRatingAssessment(review_id=10, negative_rating=1, negative_at=datetime(2026, 12, 4, 21, 5),
                                   last_rating=4, last_observed_at=datetime(2026, 12, 6), applied_threshold=2),
            NegativeReviewClassification(account_id="zhelezoglo", feedback_id="same", primary_reason_code="packaging",
                                         reason_codes_json='["packaging","other","other"]'),
            ReturnSnapshot(account_id="zhelezoglo", request_number="claim", source="official",
                           raw_json='{"nm_id":100,"dt":"2026-12-05T00:31:00","userReasonID":8,"userReason":"Дефект","status":2,"price":9999,"currency_code":"643"}'),
            ReturnSnapshot(account_id="darashina", request_number="claim", source="internal_archive",
                           raw_json='{"nmID":100,"dt":"2026-12-04","status":2}'),
            ManagerReport(id=1, account_id="zhelezoglo", chat_id=1, amount_kopecks=999999, report_date=date(2026, 11, 1),
                          review_feedback_id="same"),
            ManagerReport(id=2, account_id="darashina", chat_id=2, report_date=date(2026, 12, 5)),
            ManagerReport(id=3, account_id="zhelezoglo", chat_id=3, review_feedback_id="same", report_date=date(2026, 11, 1)),
        ])
        for op_id, account, report, day, code, amount, voided in (
            (1, "zhelezoglo", 1, date(2026, 12, 5), "in_lk", 14001, False),
            (2, "zhelezoglo", 1, date(2026, 12, 5), "partial_compensation", 2100, False),
            (3, "zhelezoglo", 1, date(2026, 12, 5), "write_off", 900, True),
            (4, "zhelezoglo", 1, None, "reverse_logistics", 720, False),
            (5, "darashina", 2, date(2026, 11, 1), "replacement", 1800, False),
        ):
            db.add(ManagerReportOperation(id=op_id, report_id=report, account_id=account, client_key=f"test-key-{op_id}",
                                          operation_date=day, operation_type=code, amount_kopecks=amount,
                                          voided_at=datetime.now() if voided else None))
        db.commit()
    def test_db():
        with Session(engine) as db:
            yield db
    monkeypatch.setitem(app.dependency_overrides, get_report_db, test_db)
    client = TestClient(app)
    import app.main as main_module
    monkeypatch.setitem(app.dependency_overrides, main_module.get_db, test_db)
    monkeypatch.setattr(main_module, "auth_session_factory", sessionmaker(engine))
    sign_in_pilot(client, main_module.auth_session_factory)
    yield client
    client.close()
    engine.dispose()


def summary(api, **params):
    response = api.get("/api/analytics/products", params=params)
    response.raise_for_status()
    return response.json()


def test_hierarchy_respects_moscow_dates_exact_ids_and_actual_payments(api):
    scope = {"period": "day", "anchor": "2026-12-05"}
    result = summary(api, **scope)
    total = result["totals"]
    assert (total["reviews"], total["negative_reviews"], total["reports"], total["return_claims"]) == (1, 2, 1, 1)
    assert total["operations"] == 2 and total["amount_kopecks"] == 16101
    assert total["expense_amount_kopecks"] == 2100
    assert total["refund_amount_kopecks"] == 14001 and total["average_rating"] == 2
    assert total["approved_claims"] == 1 and total["net_loss_kopecks"] is None and total["return_rate_pct"] is None
    assert [(r["date"], r["amount_kopecks"]) for r in result["by_day"]] == [("2026-12-05", 16101)]
    assert {r["category"]: r["negative_reviews"] for r in result["by_category"]} == {"Техника": 1, "Дом": 1}
    assert {(r["account_id"], r["article"], r["product_name"]) for r in result["by_product"]} == {
        ("zhelezoglo", "100", "Чайник"), ("darashina", "100", "Ваза")}
    assert all(r["negative_share_pct"] == 50 for r in result["by_account"])
    reasons = result["negative_reasons"]
    assert reasons["classified_reviews"] == 1 and reasons["primary"] == [
        {"code": "packaging", "label": "Упаковка", "count": 1, "share_pct": 50}]
    assert reasons["additional"][0]["count"] == 1
    assert result["return_reasons"] == [{"code": "8", "label": "Дефект", "count": 1, "share_pct": 100}]
    assert result["undated"]["operation"] == result["undated"]["negative"] == 1
    selected = summary(api, **scope, category="ТЕХНИКА", article="100", account_id="zhelezoglo", source_kind="operation",
                       page_size=1)
    assert selected["totals"]["negative_reviews"] == 1 and selected["totals"]["reports"] == 0
    sources = selected["sources"]
    assert sources["total"] == 2 and sources["has_more"]
    link = sources["items"][0]
    query = parse_qs(urlsplit(link["href"]).query)
    assert query["account_id"] == ["zhelezoglo"] and query["report_id"] == ["1"] and query["chat_id"] == ["1"]
    assert query["operation_id"] == [str(link["operation_id"])]
    assert [r["count"] for r in selected["expense_types"] if r["code"] == "write_off"] == [0]
    assert len({(i["account_id"], i["feedback_id"]) for i in
                summary(api, **scope, source_kind="negative")["sources"]["items"]}) == 2


def test_undated_unknown_and_empty_periods_are_identifiable(api):
    all_time = summary(api)
    assert all_time["totals"]["amount_kopecks"] == 18621 and all_time["totals"]["operations"] == 4
    assert all_time["totals"]["negative_reviews"] == 3 and all_time["totals"]["approved_claims"] == 1
    assert all_time["totals"]["reports"] == 3 and all_time["totals"]["claims_with_unknown_status"] == 1
    unknown = summary(api, category_unknown=True, article_unknown=True, source_kind="negative")
    assert unknown["totals"]["negative_reviews"] == 1 and unknown["sources"]["items"][0]["day"] is None
    empty = summary(api, period="custom", date_from="2025-01-01", date_to="2025-01-02")
    assert empty["totals"]["operations"] == 0 and empty["totals"]["average_rating"] is None
    assert empty["totals"]["expense_share_pct"] is None and empty["totals"]["negative_share_pct"] is None
    for params in ({"account_id": "other"}, {"period": "custom", "date_from": "2025-02-01", "date_to": "2025-01-01"},
                   {"category": "X", "category_unknown": True}):
        assert api.get("/api/analytics/products", params=params).status_code in {404, 422}
