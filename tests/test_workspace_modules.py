import json
from datetime import date, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, Chat, ItemRatingSnapshot, OfficialOrderFeedSnapshot, OrderFeedSnapshot, OrderSnapshot, ReturnHistorySnapshot, ReturnSnapshot, ReviewSnapshot
from app.workspace_modules import workspace_analytics, workspace_meta, workspace_orders, workspace_returns, workspace_reviews


def memory_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return Session(engine)


def test_workspace_meta_unread_badges_are_scoped_and_ignore_demo_in_live(monkeypatch):
    monkeypatch.setattr("app.workspace_modules.get_settings", lambda: SimpleNamespace(demo_mode=False))
    with memory_session() as db:
        db.add_all([
            Account(id="zhelezoglo", name="Железогло", token_env="A"),
            Account(id="darashina", name="Дарашина", token_env="B"),
        ])
        db.flush()
        db.add_all([
            Chat(account_id="zhelezoglo", wb_chat_id="z1", unread=3),
            Chat(account_id="zhelezoglo", wb_chat_id="demo-z", unread=99, is_demo=True),
            Chat(account_id="darashina", wb_chat_id="d1", unread=2),
        ])
        db.commit()
        badges = {row["id"]: row["unread_count"] for row in workspace_meta(db)["accounts"]}
        assert badges == {"zhelezoglo": 3, "darashina": 2}


def test_seller_feedback_f_g_counts_saved_unique_reviews_only():
    with memory_session() as db:
        db.add(Account(id="zhelezoglo", name="Железогло", token_env="A"))
        db.add_all([
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="f1", rid="same", nm_id="123", rating=5,
                           raw_json=json.dumps({"valuation": 5, "productInfo": {"name": "Блендер", "category": "Для кухни"}, "feedbackInfo": {"excludedFromRating": []}})),
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="f2", rid="same", nm_id="123", rating=5),
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="f3", nm_id="123", rating=1,
                           raw_json=json.dumps({"feedbackInfo": {"excludeFromRating": "notProduct"}})),
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="f4", nm_id="456", rating=5,
                           raw_json=json.dumps({"productDetails": {"productName": "Лампа"}})),
        ])
        db.commit()
        products = workspace_analytics(db=db, account_id="zhelezoglo")["seller_feedback_by_product"]
        assert [(item["nm_id"], item["total_saved"], item["counted_saved"]) for item in products] == [
            ("123", 2, 1), ("456", 1, 0),
        ]
        assert products[0]["counted_stars"] == [0, 0, 0, 0, 1]
        assert products[0]["category"] == "Для кухни"
        assert products[0]["seller_sample_size"] == 2
        assert (products[1]["product_name"], products[1]["seller_sample_size"], products[1]["counted_saved"]) == ("Лампа", 0, 0)


def test_workspace_review_links_require_same_account_and_exact_rid():
    with memory_session() as db:
        db.add_all([
            Account(id="zhelezoglo", name="Железогло", token_env="A"),
            Account(id="darashina", name="Дарашина", token_env="B"),
            Account(id="pobeda", name="Победа", token_env="C"),
        ])
        db.flush()
        first = Chat(account_id="zhelezoglo", wb_chat_id="same-chat", buyer_name="Первый")
        second = Chat(account_id="darashina", wb_chat_id="same-chat", buyer_name="Второй")
        db.add_all([first, second])
        db.flush()
        db.add_all([
            OrderSnapshot(account_id="zhelezoglo", rid="shared-rid", chat_id=first.id),
            OrderSnapshot(account_id="darashina", rid="shared-rid", chat_id=second.id),
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="feedback-a", rid="shared-rid", rating=5),
            ReviewSnapshot(account_id="darashina", feedback_id="feedback-b", rid="shared-rid", nm_id="987654", rating=2, review_created_at=datetime(2026, 12, 1), status_code="temporarily_hidden", status_explicit=True, seller_answer_text="Ответ", raw_json=json.dumps({"supplierComplaints": {"feedbackComplaint": {"status": "review"}}, "productInfo": {"name": "Блендер", "supplierArticle": "B-1"}})),
            ReviewSnapshot(account_id="pobeda", feedback_id="feedback-c", rating=1),
        ])
        db.commit()

        result = workspace_reviews(db=db, account_id="darashina", rating=None, q="")
        assert [item["feedback_id"] for item in result["items"]] == ["feedback-b"]
        assert result["items"][0]["chat_id"] == second.id
        assert result["items"][0]["chat_id"] != first.id
        assert result["items"][0]["product_name"] == "Блендер"
        assert result["items"][0]["supplier_article"] == "B-1"
        assert result["items"][0]["complaint_status_raw"] == "review"
        assert {item["feedback_id"] for item in workspace_reviews(db=db, account_id="all", rating=None, q="")["items"]} == {"feedback-a", "feedback-b"}
        first_page = workspace_reviews(db=db, account_id="all", rating=None, q="", page=1, page_size=1)
        second_page = workspace_reviews(db=db, account_id="all", rating=None, q="", page=2, page_size=1)
        assert first_page["total"] == second_page["total"] == 2
        assert first_page["has_more"] is True and second_page["has_more"] is False
        assert {first_page["items"][0]["feedback_id"], second_page["items"][0]["feedback_id"]} == {"feedback-a", "feedback-b"}
        assert [item["id"] for item in workspace_meta(db)["accounts"]] == ["darashina", "zhelezoglo"]
        metrics = workspace_analytics(db=db, account_id="darashina")["counts"]
        assert metrics["temporarily_hidden_explicit"] == 1
        assert metrics["seller_answer_percent_saved"] == 100.0
        assert workspace_analytics(db=db, account_id="darashina")["complaint_statuses"] == [{"status_raw": "review", "count": 1}]
        assert workspace_analytics(db=db, account_id="zhelezoglo")["complaint_statuses"] == []
        assert workspace_analytics(db=db, account_id="zhelezoglo")["counts"]["temporarily_hidden_explicit"] == 0
        assert workspace_reviews(db=db, account_id="darashina", rating=None, q="", nm_id="987654", date_from=date(2026, 12, 1))["shown"] == 1
        assert workspace_reviews(db=db, account_id="darashina", rating=None, q="", date_from=date(2026, 12, 2))["shown"] == 0
        with pytest.raises(HTTPException) as error:
            workspace_reviews(db=db, account_id="unknown", rating=None, q="")
        assert error.value.status_code == 404
        with pytest.raises(HTTPException) as excluded:
            workspace_reviews(db=db, account_id="pobeda", rating=None, q="")
        assert excluded.value.status_code == 404


def test_workspace_returns_distinguish_claim_from_historical_fact():
    with memory_session() as db:
        db.add(Account(id="darashina", name="Дарашина", token_env="B"))
        db.flush()
        chat = Chat(account_id="darashina", wb_chat_id="chat-1")
        db.add(chat)
        db.flush()
        db.add_all([
            OrderSnapshot(account_id="darashina", rid="rid-1", chat_id=chat.id),
            ReturnSnapshot(
                account_id="darashina", request_number="claim-1", rid="rid-1",
                source="official", status="Ожидает решения",
                raw_json=json.dumps({"actionReason": "Код WB", "userReasonID": 7, "userComment": "Комментарий", "wbComment": "Ответ WB", "claimType": 3, "nmID": 12345, "imtName": "Блендер", "sizeName": "один размер", "deliveryState": 2, "dbsState": 0, "marketplaceOrderID": "order-1", "price": 1000, "currencyCode": 643, "status": 2, "statusEx": 10, "dt": "2026-12-01T10:00:00Z", "actions": ["approve2", "reject1"]}),
            ),
            ReturnHistorySnapshot(account_id="darashina", sale_id="R-history", rid="rid-1", amount=200),
        ])
        db.commit()

        result = workspace_returns(db=db, account_id="darashina", q="")
        assert result["items"][0]["chat_id"] == chat.id
        assert result["items"][0]["reason_code"] == "7"
        assert result["items"][0]["wb_comment"] == "Ответ WB"
        assert result["items"][0]["status_ex"] == "10"
        assert result["items"][0]["status_code_raw"] == "2"
        assert result["items"][0]["actions_raw"] == ["approve2", "reject1"]
        assert result["items"][0]["created_at"] == "2026-12-01T10:00:00Z"
        assert result["items"][0]["nm_id"] == "12345"
        assert result["items"][0]["product_name"] == "Блендер"
        assert result["items"][0]["delivery_state_raw"] == "2"
        assert result["items"][0]["marketplace_order_id"] == "order-1"
        assert result["items"][0]["raw_price"] == "1000"
        assert result["history"][0]["sale_id"] == "R-history"
        assert "не является заявкой" in result["scope"]
        metrics = workspace_analytics(db=db, account_id="darashina")
        assert metrics["counts"]["returns_saved"] == 1
        assert metrics["counts"]["return_history_saved"] == 1
        assert metrics["counts"]["reviews_saved"] == 0
        assert metrics["return_reasons"] == [{"code": "7", "label": None, "count": 1}]  # actionReason is not the buyer reason
        assert metrics["return_statuses_raw"] == [{"status": "2", "status_ex": "10", "count": 1}]


def test_order_feed_is_scoped_and_exposes_only_verified_fields():
    with memory_session() as db:
        db.add_all([
            Account(id="zhelezoglo", name="Железогло", token_env="A"),
            Account(id="darashina", name="Дарашина", token_env="B"),
            Account(id="pobeda", name="Победа", token_env="C"),
        ])
        db.flush()
        db.add_all([
            OrderFeedSnapshot(account_id="zhelezoglo", feed_order_id="o-z", product_name="Лампа", seller_price_raw=12345, status_raw="returnDefective"),
            OrderFeedSnapshot(account_id="darashina", feed_order_id="o-d", product_name="Дрель", vendor_code="D-1", status_raw="return"),
            OrderFeedSnapshot(account_id="darashina", feed_order_id="o-d2", status_raw="cancel", cancel_type_raw="receipt"),
            OrderFeedSnapshot(account_id="pobeda", feed_order_id="o-p", product_name="Победа"),
            OfficialOrderFeedSnapshot(account_id="darashina", srid="official-d", nm_id="123", status="buyout", seller_price=1500),
            OfficialOrderFeedSnapshot(account_id="pobeda", srid="official-p", nm_id="999"),
            ItemRatingSnapshot(account_id="darashina", nm_id="123", feedback_rating=4.2, feedback_count=42, period_start="2026-11-01", period_end="2026-12-01"),
        ])
        db.commit()
        result = workspace_orders(db=db, account_id="all", q="")
        assert {item["feed_order_id"] for item in result["items"]} == {"o-z", "o-d", "o-d2"}
        first_page = workspace_orders(db=db, account_id="all", q="", page=1, page_size=2)
        second_page = workspace_orders(db=db, account_id="all", q="", page=2, page_size=2)
        assert first_page["feed_total"] == second_page["feed_total"] == 3
        assert first_page["has_more"] is True and second_page["has_more"] is False
        assert {item["feed_order_id"] for item in first_page["items"] + second_page["items"]} == {"o-z", "o-d", "o-d2"}
        assert all("seller_price_raw" not in item and "chat_id" not in item for item in result["items"])
        assert [item["srid"] for item in result["official_items"]] == ["official-d"]
        metrics = workspace_analytics(db=db, account_id="darashina")
        assert metrics["counts"]["official_orders_saved"] == 1
        assert metrics["counts"]["feed_returns_saved"] == 1
        assert metrics["counts"]["feed_return_share_saved"] == 50.0
        assert metrics["counts"]["feed_cancellations_saved"] == 1
        assert workspace_analytics(db=db, account_id="zhelezoglo")["counts"]["feed_return_share_saved"] == 100.0
        assert metrics["item_ratings"][0]["nm_id"] == "123"
        assert [item["feed_order_id"] for item in workspace_orders(db=db, account_id="darashina", q="Дрель")["items"]] == ["o-d"]
        with pytest.raises(HTTPException):
            workspace_orders(db=db, account_id="pobeda", q="")


def test_order_feed_links_require_matching_cabinet_id_article_and_full_creation_time():
    cabinet, other = "zhelezoglo", "darashina"
    created = "2026-01-02T03:04:05+03:00"
    updated = "2026-11-18T12:15:00+03:00"
    with memory_session() as db:
        db.add_all([Account(id=cabinet, name="А", token_env="A"), Account(id=other, name="Б", token_env="B")])
        db.flush()
        for key, seller_cabinet, seller_sku, seller_date, official_sku, official_date in [
            ("proven", cabinet, "42", created, "42", created),
            ("wrong-cabinet", other, "42", created, "42", created),
            ("wrong-sku", cabinet, "43", created, "42", created),
            ("wrong-time", cabinet, "42", updated, "42", created),
            ("partial", cabinet, "42", None, "42", None),
            ("day-only", cabinet, "42", "2026-01-02", "42", "2026-01-02"),
            ("invalid", cabinet, "42", "unknown", "42", "unknown"),
            ("no-sku", cabinet, "", created, "", created),
        ]:
            db.add_all([
                OrderFeedSnapshot(account_id=seller_cabinet, feed_order_id=key, product_id_raw=seller_sku,
                                  created_raw=seller_date, updated_raw=updated, status_raw="created",
                                  product_name="Пробный товар", vendor_code="T-1", subject_name="Предмет",
                                  seller_price_raw=9900, is_b2b=False),
                OfficialOrderFeedSnapshot(account_id=cabinet, srid=key, nm_id=official_sku,
                                          created_at_wb=official_date, status="buyout", seller_price=125),
            ])
        db.commit()
        result = workspace_orders(db=db, account_id="all", q="")
        assert [row["official_srid"] for row in result["items"] if row["official_srid"]] == ["proven"]
        assert [row["srid"] for row in result["official_items"] if row["seller_evidence"]] == ["proven"]
        # A filter can select just one of the source lists.
        seller_page = workspace_orders(db=db, account_id=cabinet, q="Пробный товар")
        matched = next(row for row in seller_page["items"] if row["official_srid"])
        assert not seller_page["official_items"]
        assert (matched["updated_raw"], matched["is_b2b"], matched["product_id_raw"]) == (updated, False, "42")
        exact = workspace_orders(db=db, account_id=cabinet, q="", srid="proven")
        assert not exact["items"] and exact["official_total"] == 1
        official = exact["official_items"][0]
        assert official["seller_evidence"] == {
            "product_name": "Пробный товар", "vendor_code": "T-1", "subject_name": "Предмет",
        }
        assert official["seller_price"] == 125 and official["status"] == "buyout"
