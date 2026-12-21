"""Period coverage, zero versus unknown, overlap corrections and cabinet isolation."""
import json
from datetime import date, datetime, timezone
from sqlalchemy import select
from tests.test_seller_full_product import sessions
from app.models import Chat, SellerProductDetail, SellerProductMetricsHistory
from app.seller_product_metrics import normalise_metric
from app.seller_daily_orders import daily_orders_summary
from app.seller_metrics_summary import seller_metrics_summary


def facts(nm, pairs):
    return json.dumps({"nmID":int(nm),"orderHistory":normalise_metric("orderHistory",{
        "error":False,"data":{"orders":[{"dt":day,"count":count} for day,count in pairs]}})})


def add(db, pairs, observed, *, archived=False, nm="123", account="zhelezoglo", period="2026-12-01"):
    values=dict(account_id=account,nm_id=nm,observed_at=datetime.fromisoformat(observed),
                facts_json=facts(nm,pairs))
    row=(SellerProductMetricsHistory(**values,period_start=date.fromisoformat(period),period_end=date(2026,12,7))
         if archived else SellerProductDetail(**values,kind="metrics"))
    db.add(row);db.flush()
    return row


def products(*keys):
    return {key:dict(account_id=key[0],article=key[1],account_name=key[0],product_name="Product")
            for key in (keys or [("zhelezoglo","123")])}


def test_overlapping_history_uses_latest_daily_count_and_keeps_older_days(sessions):
    with sessions.begin() as db:
        add(db,[("2026-12-05",2),("2026-12-06",3)],"2026-12-07T08:00:00",archived=True)
        add(db,[("2026-12-06",4),("2026-12-07",0)],"2026-12-08T08:00:00")
        data=daily_orders_summary(db,products(),start=date(2026,12,5),end=date(2026,12,7))
        row=data["rows"][0]
        assert row["orders"]==6 and row["days_with_data"]==3 and row["days_without_data"]==0
        assert row["partial_days"]==0
        assert [x["orders"] for x in data["by_day"]]==[2,4,0]
        one=daily_orders_summary(db,products(),start=date(2026,12,7),end=date(2026,12,7))["rows"][0]
        assert one["orders"]==0 and one["days_with_data"]==1
        missing=daily_orders_summary(db,products(),start=date(2026,11,1),end=date(2026,11,30))["rows"][0]
        assert missing["orders"] is None and missing["days_without_data"]==30
        month=daily_orders_summary(db,products(),start=date(2026,12,1),end=date(2026,12,31))["rows"][0]
        assert month["orders"]==6 and month["days_without_data"]==28


def test_cabinet_filter_and_all_time_day_gaps_are_not_zero(sessions):
    with sessions.begin() as db:
        add(db,[("2026-12-05",2)],"2026-12-06T08:00:00",archived=True)
        add(db,[("2026-12-07",3)],"2026-12-08T08:00:00")
        add(db,[("2026-12-07",100)],"2026-12-08T08:00:00",account="other")
        row=daily_orders_summary(db,products())["rows"][0]
        assert row["orders"]==5 and row["days_without_data"]==1
        both=daily_orders_summary(db,products(("zhelezoglo","123"),("other","123")))
        assert len(both["rows"])==2 and both["by_day"][-1]["orders"]==103
        assert both["by_day"][0]["products_with_data"]==1 and both["by_day"][0]["products_total"]==2


def test_observation_day_stays_partial_until_later_day_observation(sessions):
    with sessions.begin() as db:
        row=add(db,[("2026-12-07",0)],"2026-12-07T20:59:00")
        assert daily_orders_summary(db,products())["rows"][0]["partial_days"]==1
        # UTC 21:00 is the next Moscow day.
        row.observed_at=datetime(2026,12,7,21);db.flush()
        assert daily_orders_summary(db,products())["rows"][0]["partial_days"]==0


def test_equal_timestamp_conflict_is_unknown_and_newer_source_resolves_it(sessions):
    with sessions.begin() as db:
        add(db,[("2026-12-06",2)],"2026-12-07T08:00:00",archived=True)
        row=add(db,[("2026-12-06",9)],"2026-12-07T08:00:00")
        data=daily_orders_summary(db,products(),start=date(2026,12,6),end=date(2026,12,6))
        assert data["rows"][0]["orders"] is None and data["rows"][0]["conflicting_days"]==1
        assert data["by_day"]==[]
        row.observed_at=datetime(2026,12,7,8,1);db.flush()
        data=daily_orders_summary(db,products())
        assert data["rows"][0]["orders"]==9 and data["rows"][0]["conflicting_days"]==0


def test_invalid_identity_json_future_or_boolean_count_is_not_used(sessions):
    with sessions.begin() as db:
        row=add(db,[("2026-12-06",2)],"2026-12-07T08:00:00")
        for raw in ('not json','{"nmID":999,"orderHistory":{"orders":[{"dt":"2026-12-06","count":1}]}}',
                    '{"nmID":123,"orderHistory":{"orders":[{"dt":"2026-12-06","count":true}]}}',
                    facts("123",[("2026-12-08",1)])):
            row.facts_json=raw;db.flush()
            data=daily_orders_summary(db,products())
            assert data["rows"][0]["orders"] is None and data["invalid_records"]==1


def test_existing_product_filters_deduplicate_chat_and_exclude_missing_articles(sessions):
    with sessions.begin() as db:
        add(db,[("2026-12-06",2)],"2026-12-07T08:00:00")
        db.add(Chat(account_id="zhelezoglo",wb_chat_id="duplicate",article="123"));db.flush()
        result=seller_metrics_summary(db,{"zhelezoglo":"Ж"})["daily_orders"]
        assert len(result["rows"])==2 and sum(x["orders"] or 0 for x in result["rows"])==2
        assert len(seller_metrics_summary(db,{"zhelezoglo":"Ж"},article="123")["daily_orders"]["rows"])==1
        assert seller_metrics_summary(db,{"zhelezoglo":"Ж"},article_unknown=True)["daily_orders"]["rows"]==[]
        assert seller_metrics_summary(db,{"zhelezoglo":"Ж"},category="несуществующая")["daily_orders"]["rows"]==[]
        assert all(r["orders"] is None for r in seller_metrics_summary(db,{"other":"Д"})["daily_orders"]["rows"])
