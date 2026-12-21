from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.main import app, get_db
from app.database import Base
from app.models import Account, Chat, ManagerReport, ReturnSnapshot, ReviewSnapshot
from app.reporting import get_report_db


def test_report_autosave_is_scoped_and_listed_without_phone(two_synthetic_accounts, monkeypatch, sign_in_pilot):
    monkeypatch.setattr("app.reporting.utcnow", lambda: datetime(2026, 12, 8, 9, tzinfo=timezone.utc))
    monkeypatch.setattr("app.report_operations.utcnow", lambda: datetime(2026, 12, 8, 9, tzinfo=timezone.utc))
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([
            Account(id="zhelezoglo", name="Тестовый", token_env="Z", enabled=True),
            Account(id="darashina", name="Демо", token_env="D", enabled=True),
        ])
        db.flush()
        db.add_all([
            Chat(id=1, account_id="zhelezoglo", wb_chat_id="z1", article="123", product="Блендер"),
            Chat(id=2, account_id="darashina", wb_chat_id="d1", article="123", product="Другой блендер"),
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="f1", rating=2, review_created_at=datetime(2026, 12, 3), status_code="temporarily_hidden", status_explicit=True),
            ReviewSnapshot(account_id="darashina", feedback_id="f2", rating=2, review_created_at=datetime(2026, 12, 4)),
            ReturnSnapshot(account_id="zhelezoglo", request_number="claim-1", raw_json='{"nmID":456,"dt":"2026-12-03T11:00:00"}'),
        ])
        db.commit()

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_report_db] = test_db
    client = TestClient(app, base_url="http://127.0.0.1:8810")
    try:
        wrong = client.post("/api/chats/1/reports", json={"account_id": "darashina"})
        assert wrong.status_code == 404
        created = client.post("/api/chats/1/reports", json={"account_id": "zhelezoglo"})
        assert created.status_code == 201
        report_id = created.json()["id"]
        reopened = client.post("/api/chats/1/reports", json={"account_id": "zhelezoglo"})
        assert reopened.json()["id"] == report_id
        assert created.json()["nm_id"] == "123"
        assert created.json()["status"] == "draft"

        blocked = client.patch(f"/api/reports/{report_id}", json={
            "account_id": "zhelezoglo", "review_feedback_id": "f2",
        })
        assert blocked.status_code == 422
        saved = client.patch(f"/api/reports/{report_id}", json={
            "account_id": "zhelezoglo", "employee_name": "Мария", "return_channel": "outside_lk",
            "return_phone": "+70000000000", "amount_kopecks": 150000,
            "product_name": "Блендер обновлён", "nm_id": "456",
            "comment": "Вопрос урегулирован", "negative_result": "supplemented",
            "review_feedback_id": "f1", "status": "complete",
        })
        assert saved.status_code == 200
        assert saved.json()["amount_kopecks"] == 150000
        assert saved.json()["product_name"] == "Блендер обновлён"
        assert client.get(f"/api/reports/{report_id}?account_id=darashina").status_code == 404
        # Keep the original authorless entry; only the owner may open the history.
        assert client.get("/api/reports?account_id=zhelezoglo").status_code == 401
        sessions = sessionmaker(engine)
        monkeypatch.setattr("app.main.auth_session_factory", sessions)
        monkeypatch.setitem(app.dependency_overrides, get_db, test_db)
        sign_in_pilot(client, sessions, "owner")
        listed = client.get("/api/reports?account_id=zhelezoglo&status=complete").json()["reports"]
        assert len(listed) == 1 and listed[0]["id"] == report_id
        assert len(client.get("/api/reports?account_id=zhelezoglo&employee=Мария").json()["reports"]) == 1
        assert client.get("/api/reports?account_id=zhelezoglo&employee=Другой").json()["reports"] == []
        assert "return_phone" not in listed[0]
        assert client.get("/api/reports?account_id=darashina").json()["reports"] == []
        summary = client.get("/api/report-summary?account_id=zhelezoglo").json()
        assert summary["completed"] == 1
        assert summary["returns"]["outside_lk"] == {"count": 1, "amount_kopecks": 150000}
        assert summary["employees"] == [{"account_id": "zhelezoglo", "employee_id": None, "name": "Автор не установлен", "completed_reports": 1,
                                          "returns_in_lk": 0, "returns_outside_lk": 1,
                                          "reported_amount_kopecks": 150000, "returns_with_amount": 1,
                                          "operation_count": 1,
                                          "review_results_with_id": 1}]
        assert summary["unique_linked_reviews"] == 1
        assert summary["reviews"]["negative"] == 1
        assert summary["reviews"]["covered_negative_reported"] == 1
        # A later result belongs to the week it was recorded, not the review's publication week.
        assert summary["negative_trend"] == [
            {"week_start": "2026-11-30", "incoming": 1, "covered_reported": 0},
            {"week_start": "2026-12-07", "incoming": 0, "covered_reported": 1},
        ]
        assert summary["rating_trend"] == [{"week_start": "2026-11-30", "count": 1, "average": 2.0}]
        assert summary["reviews"]["average_rating"] == 2.0
        assert summary["reviews"]["rating_counts"]["2"] == 1
        assert summary["products"][0]["nm_id"] == "456"
        assert summary["products"][0]["f12_claims"] == 1
        other_summary = client.get("/api/report-summary?account_id=darashina").json()
        assert other_summary["completed"] == 0
        assert other_summary["negative_trend"] == [{"week_start": "2026-11-30", "incoming": 1, "covered_reported": 0}]
        assert other_summary["rating_trend"] == [{"week_start": "2026-11-30", "count": 1, "average": 2.0}]
        outside = client.get("/api/report-summary?account_id=zhelezoglo&date_from=2026-12-04&date_to=2026-12-04").json()
        assert outside["reviews"]["saved"] == 0
        assert outside["reviews"]["temporarily_hidden_explicit"] == 0
        assert outside["reviews"]["average_rating"] is None
        assert outside["reviews"]["rating_counts"]["2"] == 0
        assert all(item["f12_claims"] == 0 for item in outside["products"])
        with Session(engine) as db:
            assert db.query(ManagerReport).count() == 1
    finally:
        app.dependency_overrides.pop(get_report_db, None)
        engine.dispose()
