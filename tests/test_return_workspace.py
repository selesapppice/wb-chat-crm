import json
from datetime import datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.database import Base, migrate_sqlite_schema
from app.models import (Account, Chat, ManagerReport, ManagerReportOperation, OfficialOrderFeedSnapshot,
                        OrderSnapshot, ProductSnapshot, ReturnHistorySnapshot, ReturnSnapshot, ReviewSnapshot)
from app.return_links import CHAT_RID_SQL, MARKET_ID_SQL, RAW_RID_SQL, return_claims_for_chat
from app.workspace_modules import workspace_returns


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


def claim(number, raw=None, *, account="zhelezoglo", **fields):
    return ReturnSnapshot(account_id=account, request_number=number, raw_json=json.dumps(raw or {}), **fields)


def detail(db, number, account="zhelezoglo"):
    return workspace_returns(db, account_id=account, request_number=number)["items"][0]


def test_sorted_unbounded_claim_journal_and_independent_history(db):
    db.add_all(claim(f"C-{i}", {"dt": "2026-12-01T10:00:00Z"}) for i in range(1207))
    db.add_all([claim("дАтА", {"dt": "2026-11-01", "dt_update": "2026-12-02T03:00:00+03:00"}),
                claim("unknown", {"dt": "invalid"}, refreshed_at=datetime(2030, 1, 1)),
                claim("other", account="pobeda"),
                ReturnHistorySnapshot(account_id="zhelezoglo", sale_id="R-1", rid="R1"),
                ReturnHistorySnapshot(account_id="zhelezoglo", sale_id="R-2", rid="R2")])
    db.commit()
    db.expunge_all()
    loaded = []

    @event.listens_for(db, "loaded_as_persistent")
    def observe_loaded(session, row):
        if isinstance(row, ReturnSnapshot):
            loaded.append(row.request_number)

    first = workspace_returns(db, page_size=1, history_page=2, history_page_size=1)
    assert first["total"] == 1209 and first["items"][0]["request_number"] == "дАтА"
    assert first["history_total"] == 2 and not first["history_has_more"] and len(first["history"]) == 1
    assert workspace_returns(db, page=1208, page_size=1)["items"][0]["request_number"] == "C-0"
    assert workspace_returns(db, page=1209, page_size=1)["items"][0]["request_number"] == "unknown"
    assert loaded == ["дАтА", "C-0", "unknown"]
    assert workspace_returns(db, q="даТа")["total"] == 1
    assert workspace_returns(db, q="%_")["total"] == 0
    assert workspace_returns(db, q="R-2")["history_total"] == 1
    with pytest.raises(HTTPException) as ambiguous:
        workspace_returns(db, account_id="all", request_number="C-0")
    assert ambiguous.value.status_code == 422


def test_claim_projected_media_dates_reason_and_decision_are_separate(db):
    photo = "//claim-basket-01.wbbasket.ru/path/a.jpg"
    video = "https://video.wb.ru/path/1.mp4"
    db.add_all([
        claim("mixed", {"nmID": "1", "userReasonID": 3, "actionReason": 4, "userComment": "Текст",
            "price": 1500, "currencyCode": 643, "status": 0, "statusEx": 0,
            "delivery_dt": "2026-01-03T11:00:00Z", "orderDt": "2026-01-01",
            "autoApproveAt": "2026-01-08T11:00:00+03:00",
            "photos": [None, {"url": photo}, photo, "https://evil.example/1.jpg", "https://user@wb.ru/a"],
            "videoPaths": [{"path": video}, "javascript:alert(1)", "https://[bad", "/relative"]},
              source="internal", status="Код WB: 0; расширенный: 0"),
        claim("archived", {"_crm_archive": True, "autoApproveAt": "2026-01-08T00:00:00Z", "decisionText": "Отклонена"}),
        claim("unknown-tz", {"autoApproveAt": "2026-01-08T11:00:00"}),
        ProductSnapshot(account_id="zhelezoglo", nm_id="1", card_json='{"title":"Ваза","vendor_code":"KV-10"}'),
    ])
    db.commit()
    mixed = detail(db, "mixed")
    assert mixed["photos"] == ["https:" + photo] and mixed["videos"] == [video]
    assert mixed["status_label"] is None and mixed["decision_label"] is None
    assert (mixed["reason"], mixed["reason_code"], mixed["wb_reason"], mixed["comment"]) == (None, "3", "4", "Текст")
    assert mixed["raw_price"] == "1500" and mixed["amount"] is None
    assert mixed["product_name"] == "Ваза" and mixed["supplier_article"] == "KV-10"
    assert mixed["order_at"] == "2026-01-01" and mixed["buyout_at"] is None
    assert mixed["auto_approve_at"] == "2026-01-08T11:00:00+03:00"
    assert detail(db, "archived")["auto_approve_at"] is None
    assert detail(db, "archived")["decision_label"] == "Отклонена"
    assert detail(db, "unknown-tz")["auto_approve_at"] is None


def test_forward_reverse_links_and_reported_operations_require_exact_ids(db):
    chat = Chat(id=1, account_id="zhelezoglo", wb_chat_id="buyer-z", article="15")
    order = OrderSnapshot(account_id="zhelezoglo", rid="R1", order_id="O1", nm_id="15", chat_id=1,
                          source="chat", raw_json='{"priceCurrency":"RUB"}', order_price=2300)
    db.add_all([chat, Chat(id=2, account_id="darashina", wb_chat_id="buyer-d"),
                Chat(id=3, account_id="zhelezoglo", wb_chat_id="other-chat"), order,
                OrderSnapshot(account_id="darashina", rid="R1", order_id="O1", nm_id="15", chat_id=2),
                OrderSnapshot(account_id="zhelezoglo", rid="R2", order_id="O2", nm_id="15"),
                claim("exact", {"srID":"R1","nmID":15}, rid="R1"),
                claim("legacy", {"details":{"marketplaceOrderID":"O1","nmID":15}}),
                claim("raw-rid", {"details":{"srID":"R1"}}),
                claim("contradiction", {"marketplaceOrderID":"O2"}, rid="R1"),
                claim("wrong-article", {"nmID":"16"}, rid="R1"),
                claim("conflicting-rid", {"srID":"R2"}, rid="R1"),
                claim("no-order", {"nmID":15}), claim("exact", account="darashina", rid="R1"),
                ReviewSnapshot(account_id="zhelezoglo", feedback_id="f1", rid="R1", nm_id="15", rating=2),
                ReviewSnapshot(account_id="zhelezoglo", feedback_id="f2", rid="R1", nm_id="15"),
                ReviewSnapshot(account_id="zhelezoglo", feedback_id="conflict", rid="R1", nm_id="15", raw_json='{"srid":"R2"}'),
                ReviewSnapshot(account_id="darashina", feedback_id="foreign", rid="R1"),
                ReturnHistorySnapshot(account_id="zhelezoglo", rid="R1", sale_id="R-history", amount=132, currency="RUB"),
                ReturnHistorySnapshot(account_id="zhelezoglo", rid="R2", sale_id="unrelated"),
                ManagerReport(id=1, account_id="zhelezoglo", chat_id=1, return_request_number="exact"),
                ManagerReport(id=2, account_id="darashina", chat_id=2, return_request_number="exact"),
                ManagerReport(id=3, account_id="zhelezoglo", chat_id=3),
                ManagerReportOperation(report_id=1, account_id="zhelezoglo", client_key="dup", return_request_number="exact", operation_type="in_lk", amount_kopecks=100),
                ManagerReportOperation(report_id=3, account_id="zhelezoglo", client_key="active", return_request_number="exact", operation_type="in_lk", amount_kopecks=200),
                ManagerReportOperation(report_id=3, account_id="zhelezoglo", client_key="voided", return_request_number="legacy", operation_type="in_lk", amount_kopecks=300, voided_at=datetime.now()),
    ])
    db.commit()
    exact = detail(db, "exact")
    assert exact["chat_id"] == 1 and exact["order"]["order_id"] == "O1"
    assert (exact["amount"], exact["currency"], exact["amount_source"]) == (2300, "RUB", "linked_order")
    assert {v["feedback_id"] for v in exact["reviews"]} == {"f1","f2"}
    assert [v["sale_id"] for v in exact["related_history"]] == ["R-history"]
    assert {r["id"] for r in exact["reports"]} == {1, 3} and len(exact["reports"]) == 2
    assert [r["sale_id"] for r in workspace_returns(db, account_id="zhelezoglo", request_number="exact")["history"]] == ["R-history"]
    assert detail(db, "legacy")["chat_id"] == 1 and not detail(db, "legacy")["reports"]
    for number in ("contradiction", "no-order", "wrong-article", "conflicting-rid"):
        row = detail(db, number)
        assert row["chat_id"] is None and row["order"] is None and not row["reviews"] and not row["related_history"]
    assert {row.request_number for row in return_claims_for_chat(db, chat, order, "R1")} == {"exact", "legacy", "raw-rid"}
    assert not return_claims_for_chat(db, chat, order, "wrong")
    assert not return_claims_for_chat(db, db.get(Chat, 3), order, "R1")
    assert not return_claims_for_chat(db, db.get(Chat, 3), None, "R1")
    db.add(OrderSnapshot(account_id="zhelezoglo", order_id="O1", rid="duplicate", nm_id="15"))
    db.commit()
    assert detail(db, "legacy")["order"] is None
    assert "legacy" not in {r.request_number for r in return_claims_for_chat(db, chat, order, "R1")}


def test_indexes_cover_legacy_order_lookups_and_recreate_on_existing_db(db):
    db.add_all([ReturnSnapshot(account_id="zhelezoglo", request_number="corrupt", raw_json="truncated"),
                claim("feed", rid="RID"), OfficialOrderFeedSnapshot(account_id="zhelezoglo", srid="RID", status="sold",
                                                                   seller_price=230000)])
    db.commit()
    assert detail(db, "feed")["order"]["status"] == "sold" and detail(db, "feed")["amount"] is None
    engine = db.get_bind()
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_return_account_raw_rid")
    migrate_sqlite_schema(engine)
    with engine.connect() as conn:
        for expression, name in ((RAW_RID_SQL, "ix_return_account_raw_rid"), (MARKET_ID_SQL, "ix_return_account_market_id")):
            plan = conn.exec_driver_sql(
                f"EXPLAIN QUERY PLAN SELECT id FROM return_snapshots WHERE account_id=? AND {expression}=?",
                ("zhelezoglo", "RID"),
            ).all()
            assert any(name in str(result) and "<expr>=?" in str(result) for result in plan)
        direct = conn.exec_driver_sql(
            f"EXPLAIN QUERY PLAN SELECT id FROM chats WHERE account_id=? AND {CHAT_RID_SQL} IN (?, ?)",
            ("zhelezoglo", "a", "b")).all()
        assert any("ix_chat_account_card_rid" in str(result) and "<expr>=?" in str(result) for result in direct)


def test_direct_chat_card_link_is_symmetric_scoped_and_unambiguous_without_order_cache(db):
    chat = Chat(id=1, account_id="zhelezoglo", wb_chat_id="buyer", raw_json='{"goodCard":{"rid":"rid","nmID":80}}')
    db.add_all([chat, Chat(id=2, account_id="darashina", wb_chat_id="other-shop", raw_json=chat.raw_json),
                claim("direct", {"nm_id": 80}, rid="rid"), claim("another-product", {"nm_id": 81}, rid="rid")])
    db.commit()
    assert detail(db, "direct")["chat_id"] == 1 and detail(db, "direct")["order"] is None
    assert detail(db, "another-product")["chat_id"] is None
    assert [r.request_number for r in return_claims_for_chat(db, chat, None, "rid")] == ["direct"]
    db.add(Chat(account_id="zhelezoglo", wb_chat_id="duplicate", raw_json=chat.raw_json))
    db.commit()
    assert detail(db, "direct")["chat_id"] is None
    assert not return_claims_for_chat(db, chat, None, "rid")


def test_official_status_and_amount_use_original_source_and_checked_seller_identity(db):
    def projection(fields, **flags):
        return {"source": "seller_internal_fetch", "fields": fields, **flags}

    seller = {"ID": "seller", "srID": "rid", "marketplaceOrderID": "order", "nmID": "12",
              "userComment": "Комментарий", "imtName": "Название Seller", "dtUpdate": "2026-02-01T10:00:00+03:00",
              "price": 8000, "currencyCode": 643, "status": 2, "statusEx": 10,
              "autoApproveAt": "2026-02-02T10:00:00+03:00"}
    chat = Chat(id=1, account_id="zhelezoglo", wb_chat_id="buyer", article="12", raw_json='{"goodCard":{"rid":"rid"}}')
    order = OrderSnapshot(account_id="zhelezoglo", rid="rid", order_id="order", nm_id="12", chat_id=1)
    db.add_all([chat, order,
                claim("seller", {"id": "seller", "product_name": "Название WB", "_crm_seller": projection(seller)}),
                claim("market", {"id": "market", "_crm_seller": projection({"ID": "market", "marketplaceOrderID": "order"})}),
                claim("conflict", {"id": "conflict", "_crm_seller": projection(seller)}),
                claim("flagged", {"id": "flagged", "_crm_seller": projection({**seller, "ID": "flagged"}, identity_conflict=True)}),
                claim("official", {"id": "official", "status": 2, "status_ex": 10, "price": 157, "currency_code": "643",
                                   "dt": "2026-01-03T11:00:00", "autoApproveAt": "2026-03-01T00:00:00Z"}),
                claim("new-code", {"status": 99, "status_ex": 404}, status="Ожидает решения"),
                claim("inferred-status", {"_crm_archive": True}, status="Обработана"),
                claim("internal", {"status": 1, "status_ex": 1, "price": 12, "currency_code": "643"}, source="internal")])
    db.commit()
    actual = detail(db, "official")
    assert (actual["status_label"], actual["decision_label"], actual["status_detail_label"]) == (
        "Одобрена", "Одобрена", "Товар возвращается продавцу")
    assert actual["auto_approve_at"] is None
    assert (actual["amount"], actual["currency"], actual["amount_source"]) == (157, "RUB", "official_claim")
    assert actual["created_at"] == "2026-01-03T11:00:00+03:00"
    assert workspace_returns(db, page_size=1)["items"][0]["request_number"] == "seller"
    saved = detail(db, "seller")
    assert saved["product_name"] == "Название WB"
    assert (saved["chat_id"], saved["order"]["rid"], saved["comment"], saved["raw_price"]) == (1, "rid", "Комментарий", None)
    assert all(saved[field] is None for field in ("status_label", "decision_label", "amount", "auto_approve_at"))
    assert all(detail(db, "internal")[field] is None for field in ("amount", "status_label", "status_detail_label"))
    assert detail(db, "new-code")["status_label"] is None
    assert detail(db, "inferred-status")["status_label"] is None
    assert {v.request_number for v in return_claims_for_chat(db, chat, order, "rid")} == {"seller", "market"}
    for number in ("conflict", "flagged"):
        row = detail(db, number)
        assert row["order"] is None and row["chat_id"] is None and row["updated_at"] is None and row["comment"] is None
    chat.raw_json = '{"goodCard":{"rid":"different"}}'
    db.commit()
    assert detail(db, "seller")["chat_id"] is None
    assert not return_claims_for_chat(db, chat, order, "rid")
