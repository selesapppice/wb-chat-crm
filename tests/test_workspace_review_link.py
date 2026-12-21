"""A report link resolves one saved WB review, even beyond the list's first page."""

import json
from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.main import app
from app.models import Account, ReviewSnapshot
from app.workspace_modules import get_workspace_db


def test_review_deep_link_is_exact_account_scoped_and_ignores_list_filters(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'review-link.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([
            Account(id="zhelezoglo", name="Железогло", token_env="TEST_Z"),
            Account(id="darashina", name="Дарашина", token_env="TEST_D"),
        ])
        db.add(ReviewSnapshot(
            account_id="zhelezoglo", feedback_id="wb-500", nm_id="123", rating=2,
            updated_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
            raw_json=json.dumps({"_f12_observation": {
                "source": "seller_internal_fetch", "observed_at": "2026-12-05T10:00:00+00:00",
                "productInfo": {"name": "Лампа", "supplierArticle": "L-1", "category": "Свет"},
                "feedbackInfo": {"excludeFromRating": "notProduct"},
                "supplierComplaints": {"feedbackComplaint": {"status": "review"}},
            }}, ensure_ascii=False),
        ))
        db.add(ReviewSnapshot(account_id="darashina", feedback_id="wb-500", nm_id="999",
                              rating=5, raw_json='{"productInfo":{"name":"Другой товар"}}'))
        db.add_all(ReviewSnapshot(account_id="zhelezoglo", feedback_id=f"filler-{index}",
                                  nm_id="456", updated_at=datetime(2026, 12, 5, tzinfo=timezone.utc))
                   for index in range(205))
        db.commit()

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_workspace_db] = test_db
    client = TestClient(app, base_url="http://127.0.0.1:8810")
    try:
        first_page = client.get("/api/workspace/reviews", params={
            "account_id": "zhelezoglo", "page": 1, "page_size": 200,
        }).json()
        assert first_page["total"] == 206
        assert "wb-500" not in {row["feedback_id"] for row in first_page["items"]}

        focused = client.get("/api/workspace/reviews", params={
            "account_id": "zhelezoglo", "feedback_id": "wb-500", "rating": 5,
            "q": "текст которого нет", "nm_id": "999", "date_from": "2030-01-01",
            "page": 99, "page_size": 1,
        })
        assert focused.status_code == 200
        payload = focused.json()
        assert (payload["total"], payload["shown"], payload["page"], payload["pages"]) == (1, 1, 1, 1)
        item = payload["items"][0]
        assert (item["account_id"], item["feedback_id"], item["nm_id"]) == ("zhelezoglo", "wb-500", "123")
        assert (item["product_name"], item["supplier_article"], item["category_key"]) == ("Лампа", "L-1", "свет")
        assert (item["complaint_status_raw"], item["rating_exclusion_raw"], item["f12_source"]) == (
            "review", "notProduct", "seller_internal_fetch",
        )

        other = client.get("/api/workspace/reviews", params={
            "account_id": "darashina", "feedback_id": "wb-500",
        }).json()["items"]
        assert len(other) == 1 and other[0]["product_name"] == "Другой товар"
        assert client.get("/api/workspace/reviews", params={
            "account_id": "zhelezoglo", "feedback_id": "wb-500-extra",
        }).json()["items"] == []
        assert client.get("/api/workspace/reviews", params={
            "account_id": "all", "feedback_id": "wb-500",
        }).status_code == 422
    finally:
        app.dependency_overrides.pop(get_workspace_db, None)
        engine.dispose()
