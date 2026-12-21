"""AI settings are local operator intent, never an external AI/WB action."""

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import ai_settings, main as main_module
from app.database import Base
from app.models import Account


def test_ai_settings_two_users_cabinets_global_stop_and_audit(tmp_path, monkeypatch, owner_step_ready):
    engine = create_engine(f"sqlite:///{tmp_path / 'ai.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with sessions() as db:
        db.add_all([
            Account(id="zhelezoglo", name="Тестовый", token_env="A", enabled=True),
            Account(id="darashina", name="Демо", token_env="B", enabled=True),
        ])
        db.commit()
    monkeypatch.setattr(main_module, "auth_session_factory", sessions)

    def test_db():
        with sessions() as db:
            yield db

    main_module.app.dependency_overrides[main_module.get_db] = test_db
    main_module.app.dependency_overrides[ai_settings.get_ai_db] = test_db
    try:
        boss = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        worker = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        initial = boss.get("/api/ai-settings")
        assert initial.status_code == 200 and initial.json()["editable"] is False
        assert initial.json()["connected"] is False
        assert boss.patch("/api/ai-settings", json={"scope": "global", "agent": "all", "enabled": True}).status_code == 403
        assert boss.post("/api/auth/setup", json={"login": "boss", "display_name": "Руководитель",
                                                   "password": "long-manager-password"}).status_code == 201
        created = boss.post("/api/auth/users", json={"login": "worker", "display_name": "Сотрудник",
                                                     "password": "long-employee-password", "role": "employee"})
        assert created.status_code == 201
        assert worker.post("/api/auth/login", json={"login": "worker", "password": "long-employee-password"}).status_code == 200

        def change(client, scope, agent, enabled, account_id=None):
            response = client.patch("/api/ai-settings", json={"scope": scope, "account_id": account_id,
                                                               "agent": agent, "enabled": enabled})
            assert response.status_code == 200, response.text
            return response.json()

        change(boss, "global", "all", True)
        change(boss, "global", "complaints", True)
        change(boss, "account", "all", True, "zhelezoglo")
        ready = change(boss, "account", "complaints", True, "zhelezoglo")
        z = next(account for account in ready["accounts"] if account["id"] == "zhelezoglo")
        d = next(account for account in ready["accounts"] if account["id"] == "darashina")
        assert z["effective_by_settings"]["complaints"] is True
        assert z["operational"]["complaints"] is False
        assert d["effective_by_settings"]["complaints"] is False
        assert len(ready["history"]) == 4
        assert ready["history"][0]["actor_name"] == "Руководитель"
        assert ready["history"][0]["actor_user_id"] == 1
        # Shared AI settings are owner administration: neither an employee nor another manager may change them.
        deputy = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        assert boss.post("/api/auth/users", json={"login": "deputy", "display_name": "Заместитель",
                                                  "password": "long-deputy-password", "role": "manager"}).status_code == 201
        assert deputy.post("/api/auth/login", json={"login": "deputy", "password": "long-deputy-password"}).status_code == 200
        for client in (worker, deputy):
            view = client.get("/api/ai-settings")
            assert view.status_code == 200 and view.json()["editable"] is False and view.json()["signed_in"] is True
            assert client.patch("/api/ai-settings", json={"scope": "account", "account_id": "darashina",
                                                           "agent": "all", "enabled": True}).status_code == 403
            assert client.patch("/api/ai-settings/unavailable", json={"scope": "global", "agent": "complaints",
                                                                       "mode": "pause"}).status_code == 403
        assert boss.get("/api/ai-settings").json()["editable"] is True
        assert change(boss, "account", "all", True, "darashina")["accounts"][0]["id"]
        stopped = change(boss, "global", "all", False)
        z = next(account for account in stopped["accounts"] if account["id"] == "zhelezoglo")
        assert z["enabled"]["all"] is True
        assert z["effective_by_settings"]["complaints"] is False
        assert stopped["history"][0]["actor_name"] == "Руководитель"
        assert stopped["history"][0]["actor_user_id"] == 1
        assert len(change(boss, "global", "all", False)["history"]) == 6
        assert boss.patch("/api/ai-settings", json={"scope": "account", "account_id": "wrong",
                                                     "agent": "all", "enabled": True}).status_code == 404
        assert boss.patch("/api/ai-settings", json={"scope": "global", "agent": "all", "enabled": True},
                          headers={"Origin": "https://bad.example"}).status_code == 403
    finally:
        main_module.app.dependency_overrides.pop(main_module.get_db, None)
        main_module.app.dependency_overrides.pop(ai_settings.get_ai_db, None)
        engine.dispose()
