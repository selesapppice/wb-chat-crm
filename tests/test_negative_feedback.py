"""AN-05 thresholds and manual causes stay local, scoped, and audited."""

import json
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main as main_module, negative_feedback, workspace_modules
from app.database import Base
from app.models import Account, ReviewSnapshot, utcnow


def test_threshold_history_and_manual_reasons_two_users_two_cabinets(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'negative.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with sessions() as db:
        db.add_all([
            Account(id="zhelezoglo", name="Железогло", token_env="Z", enabled=True),
            Account(id="darashina", name="Дарашина", token_env="D", enabled=True),
        ])
        db.flush()
        db.add_all([
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="same-id", nm_id="123", rating=5,
                           raw_json=json.dumps({"productInfo": {"nmId": 123, "category": "Техника"}})),
            ReviewSnapshot(account_id="darashina", feedback_id="same-id", nm_id="456", rating=2,
                           raw_json=json.dumps({"productInfo": {"nmId": 456, "category": "Мебель"}})),
        ])
        db.commit()

    def test_db():
        with sessions() as db:
            yield db

    monkeypatch.setattr(main_module, "auth_session_factory", sessions)
    main_module.app.dependency_overrides[main_module.get_db] = test_db
    main_module.app.dependency_overrides[negative_feedback.get_negative_db] = test_db
    main_module.app.dependency_overrides[workspace_modules.get_workspace_db] = test_db
    try:
        boss = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        worker = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        prefix = "/api/negative-feedback"
        assert boss.get(f"{prefix}/threshold?account_id=zhelezoglo").json()["threshold"] == 3
        assert boss.patch(f"{prefix}/threshold?account_id=zhelezoglo", json={"threshold": 4}).status_code == 403
        assert boss.post("/api/auth/setup", json={"login": "boss", "display_name": "Руководитель",
                                                 "password": "long-manager-password"}).status_code == 201
        assert boss.post("/api/auth/users", json={"login": "worker", "display_name": "Сотрудник",
                                                 "password": "long-employee-password", "role": "employee"}).status_code == 201
        assert worker.post("/api/auth/login", json={"login": "worker",
                                                    "password": "long-employee-password"}).status_code == 200
        assert worker.patch(f"{prefix}/threshold?account_id=zhelezoglo", json={"threshold": 4}).status_code == 403
        changed = boss.patch(f"{prefix}/threshold?account_id=zhelezoglo", json={"threshold": 4})
        assert changed.status_code == 200, changed.text
        assert changed.json()["threshold"] == 4
        assert changed.json()["history"][0]["actor_name"] == "Руководитель"
        assert len(boss.patch(f"{prefix}/threshold?account_id=zhelezoglo", json={"threshold": 4}).json()["history"]) == 1
        assert boss.get(f"{prefix}/threshold?account_id=darashina").json()["threshold"] == 3
        assert boss.patch(f"{prefix}/threshold?account_id=zhelezoglo", json={"threshold": 6}).status_code == 422
        assert boss.patch(f"{prefix}/threshold?account_id=zhelezoglo", json={"threshold": 2},
                          headers={"Origin": "https://bad.example"}).status_code == 403
        with sessions() as db:
            assert negative_feedback.threshold_at(db, "zhelezoglo", utcnow() - timedelta(days=1)) == 3
            assert negative_feedback.threshold_at(db, "zhelezoglo", utcnow() + timedelta(days=1)) == 4

        catalog = worker.get(f"{prefix}/reasons?account_id=zhelezoglo").json()
        assert catalog["editable"] is False
        assert {"defect", "missing_parts", "packaging"}.issubset({row["code"] for row in catalog["reasons"]})
        reason = {"account_id": "zhelezoglo", "code": "noise", "label": "Шум", "scope": "category",
                  "category_key": "Техника"}
        assert worker.post(f"{prefix}/reasons", json=reason).status_code == 403
        created = boss.post(f"{prefix}/reasons", json=reason)
        assert created.status_code == 201, created.text
        assert created.json()["editable"] is True
        assert "техника" in created.json()["categories"]
        assert boss.post(f"{prefix}/reasons", json=reason).status_code == 409

        z_url = f"{prefix}/reviews/zhelezoglo/same-id"
        d_url = f"{prefix}/reviews/darashina/same-id"
        assert worker.put(z_url, json={"reason_codes": ["defect", "noise"],
                                       "primary_reason_code": "noise"}).status_code == 200
        assert worker.put(d_url, json={"reason_codes": ["noise"],
                                       "primary_reason_code": "noise"}).status_code == 422
        assert worker.put(d_url, json={"reason_codes": ["defect"],
                                       "primary_reason_code": "defect"}).status_code == 200
        z = worker.get(z_url).json()
        d = worker.get(d_url).json()
        assert z["reason_codes"] == ["defect", "noise"] and z["primary_reason_code"] == "noise"
        assert z["actor_name"] == "Сотрудник" and len(z["history"]) == 1
        assert d["reason_codes"] == ["defect"] and len(d["history"]) == 1
        assert worker.put(z_url, json={"reason_codes": ["noise", "defect"],
                                       "primary_reason_code": "noise"}).json()["history"] == z["history"]
        assert worker.put(z_url, json={"reason_codes": ["defect"],
                                       "primary_reason_code": "noise"}).status_code == 422
        with sessions() as db:
            breakdown = negative_feedback.reason_breakdown(db, {("zhelezoglo", "same-id"),
                                                               ("darashina", "same-id")})
            assert breakdown["classified_reviews"] == 2
            assert breakdown["primary"] == [{"code": "defect", "label": "Брак", "count": 1},
                                            {"code": "noise", "label": "Шум", "count": 1}]
            assert breakdown["additional"] == [{"code": "defect", "label": "Брак", "count": 1}]
        corrected = worker.put(z_url, json={"reason_codes": ["defect"],
                                            "primary_reason_code": "defect"}).json()
        assert len(corrected["history"]) == 2
        assert corrected["history"][0]["before"]["primary_reason_code"] == "noise"
        assert worker.get(f"{prefix}/reviews/zhelezoglo/unknown").status_code == 404
        card = worker.get("/api/workspace/reviews?account_id=zhelezoglo").json()["items"][0]
        assert card["reason_codes"] == ["defect"]
        assert card["primary_reason_code"] == "defect"
        assert card["current_negative_threshold"] == 4
        assert card["current_rating_is_negative"] is False  # Raised rating does not erase manual work.
    finally:
        main_module.app.dependency_overrides.pop(main_module.get_db, None)
        main_module.app.dependency_overrides.pop(negative_feedback.get_negative_db, None)
        main_module.app.dependency_overrides.pop(workspace_modules.get_workspace_db, None)
        engine.dispose()
