"""A rolling WB period must not erase the previous period or duplicate a SKU."""
import copy
import json
from datetime import date, datetime, timedelta, timezone
from sqlalchemy import select
from tests.test_seller_full_product import sessions as sessions
from tests.test_seller_product_metrics import BODIES
from app.models import SellerProductDetail, SellerProductMetricsHistory
from app.seller_product_details import save_product_details
from app.seller_product_metrics import archive_metric_snapshot, normalise_metric
from app.seller_metrics_summary import seller_metrics_summary


def test_history_survives_new_period_and_latest_same_period_wins(sessions):
    stamp=datetime(2026,12,7,8,tzinfo=timezone.utc)
    facts={"nmID":123,**{kind:normalise_metric(kind,body) for kind,body in BODIES.items()}}
    with sessions.begin() as db:
        def save(body,time):
            assert save_product_details(db,"zhelezoglo","sid-zhelezoglo",["123"],"metrics",[body],time)==1
            row=db.get(SellerProductDetail,("zhelezoglo","123","metrics"))
            assert archive_metric_snapshot(db,row)
            db.flush()
            return row
        row=save(facts,stamp)
        assert not archive_metric_snapshot(db,row)
        newer=copy.deepcopy(facts)
        newer["funnel"]["orderCount"]=7
        save(newer,stamp+timedelta(minutes=30))
        assert len(db.scalars(select(SellerProductMetricsHistory)).all())==1
        latest=copy.deepcopy(facts)
        latest["funnel"].update(start="2026-12-02",end="2026-12-08",orderCount=9)
        save(latest,stamp+timedelta(days=1))
        assert len(db.scalars(select(SellerProductMetricsHistory)).all())==2
        old=seller_metrics_summary(db,{"zhelezoglo":"Ж"},start=date(2026,12,1),end=date(2026,12,7))
        assert len(old["rows"])==1 and old["rows"][0]["orderCount"]==7
        assert old["unmatched_period"]==0
        all_time=seller_metrics_summary(db,{"zhelezoglo":"Ж"})
        assert len(all_time["rows"])==1 and all_time["rows"][0]["orderCount"]==9
        assert seller_metrics_summary(db,{"other":"Д"},start=date(2026,12,1),end=date(2026,12,7))["rows"]==[]
        changed=db.get(SellerProductDetail,("zhelezoglo","123","metrics"))
        changed.facts_json=json.dumps(facts)
        changed.observed_at=stamp-timedelta(days=1)
        assert not archive_metric_snapshot(db,changed)
        # Repeated schema creation leaves both saved periods intact.
        SellerProductMetricsHistory.__table__.create(db.bind,checkfirst=True)
        assert len(db.scalars(select(SellerProductMetricsHistory)).all())==2
