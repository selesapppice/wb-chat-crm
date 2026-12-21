from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import Session, sessionmaker

from app import main as main_module
from app.database import Base, migrate_sqlite_schema
from app.models import User, UserSession


def test_local_setup_login_roles_and_logout(tmp_path, monkeypatch, owner_step_ready):
    engine = create_engine(f"sqlite:///{tmp_path / 'auth.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(main_module, "SessionLocal", sessions)
    monkeypatch.setattr(main_module, "auth_session_factory", sessions)

    def test_db():
        with sessions() as db:
            yield db

    main_module.app.dependency_overrides[main_module.get_db] = test_db
    try:
        client = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        setup = {"login": "boss", "display_name": "Руководитель", "password": "long-secret-password"}
        assert client.get("/").status_code == 200
        assert "Первый вход" in client.get("/login").text
        assert client.post("/api/auth/setup", json=setup, headers={"Origin": "https://bad.example"}).status_code == 403
        created = client.post("/api/auth/setup", json=setup, headers={"Origin": "http://127.0.0.1:8810"})
        assert created.status_code == 201
        assert created.json()["user"]["role"] == "manager"
        assert setup["password"] not in created.text
        assert "httponly" in created.headers["set-cookie"].lower()
        assert "samesite=strict" in created.headers["set-cookie"].lower()
        assert client.post("/api/auth/setup", json=setup).status_code == 409

        with sessions() as db:
            user = db.scalar(select(User).where(User.login == "boss"))
            stored_session = db.scalar(select(UserSession))
            assert user is not None and user.password_hash != setup["password"]
            assert stored_session is not None
            assert client.cookies.get(main_module.AUTH_COOKIE) not in stored_session.token_hash

        assert client.get("/api/auth/me").json()["user"]["role"] == "manager"
        assert client.get("/api/auth/me").json()["user"]["is_owner"] is True
        assert client.get("/users").status_code == 200
        assert 'id="usersList"' in client.get("/users").text
        employee = client.post("/api/auth/users", json={"login": "worker", "display_name": "Сотрудник",
                                                          "password": "another-long-password", "role": "employee"})
        assert employee.status_code == 201
        assert client.patch("/api/auth/users/1", json={"active": False}).status_code == 409

        # A second manager account works with every section but is not the owner.
        deputy = client.post("/api/auth/users", json={"login": "deputy", "display_name": "Заместитель",
                                                        "password": "deputy-long-password", "role": "manager"})
        assert deputy.status_code == 201
        manager = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        assert manager.post("/api/auth/login", json={"login": "deputy", "password": "deputy-long-password"}).status_code == 200
        assert manager.get("/api/accounts").status_code == 200
        assert manager.get("/api/auth/me").json()["user"]["is_owner"] is False
        assert manager.get("/api/auth/users").status_code == 403
        assert manager.post("/api/auth/users", json={"login": "fourth", "display_name": "Четвёртый",
                                                      "password": "fourth-long-password"}).status_code == 403
        assert manager.patch(f"/api/auth/users/{deputy.json()['id']}", json={"role": "employee"}).status_code == 403
        assert manager.patch(f"/api/auth/users/{employee.json()['id']}", json={"active": False}).status_code == 403
        assert manager.get("/api/owner/telegram").status_code == 403
        assert manager.post("/api/local-settings/api-tokens", json={"account_id": "zhelezoglo", "token": "fake"}).status_code == 403
        assert 'id="claimForm"' in manager.get("/users").text and 'id="usersList"' not in manager.get("/users").text

        outsider = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        assert outsider.get("/api/accounts").status_code == 401
        assert outsider.get("/", follow_redirects=False).headers["location"] == "/login"
        assert outsider.post("/api/auth/login", json={"login": "worker", "password": "wrong"}).status_code == 401
        logged_in = outsider.post("/api/auth/login", json={"login": "worker", "password": "another-long-password"})
        assert logged_in.status_code == 200
        assert outsider.get("/api/accounts").status_code == 200
        staff_page = outsider.get("/users")
        assert staff_page.status_code == 200  # Only the ownership claim form; never the employee list.
        assert 'id="claimForm"' in staff_page.text and 'id="usersList"' not in staff_page.text
        assert outsider.get("/api/auth/users").status_code == 403
        assert outsider.post("/api/auth/users", json={"login": "third", "display_name": "Третий",
                                                          "password": "third-long-password"}).status_code == 403
        assert outsider.post("/api/local-settings/api-tokens", json={"account_id": "zhelezoglo", "token": "fake"}).status_code == 403
        changed = client.patch(f"/api/auth/users/{employee.json()['id']}", json={"password": "new-long-password"})
        assert changed.status_code == 200
        assert outsider.get("/api/accounts").status_code == 401
        assert outsider.post("/api/auth/login", json={"login": "worker", "password": "another-long-password"}).status_code == 401
        assert outsider.post("/api/auth/login", json={"login": "worker", "password": "new-long-password"}).status_code == 200
        assert client.post("/api/auth/logout").status_code == 200
        assert client.get("/api/accounts").status_code == 401
    finally:
        main_module.app.dependency_overrides.pop(main_module.get_db, None)
        engine.dispose()


def test_legacy_report_auth_columns_stay_unassigned(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))
        connection.execute(text("CREATE TABLE manager_reports (id INTEGER PRIMARY KEY, account_id TEXT, chat_id INTEGER)"))
        connection.execute(text("CREATE TABLE manager_report_revisions (id INTEGER PRIMARY KEY, account_id TEXT, report_id INTEGER)"))
        connection.execute(text("INSERT INTO manager_reports (id, account_id, chat_id) VALUES (1, 'zhelezoglo', 7)"))
        connection.execute(text("INSERT INTO manager_report_revisions (id, account_id, report_id) VALUES (1, 'zhelezoglo', 1)"))
    migrate_sqlite_schema(engine)
    migrate_sqlite_schema(engine)
    inspector = inspect(engine)
    assert "author_user_id" in {column["name"] for column in inspector.get_columns("manager_reports")}
    assert "actor_user_id" in {column["name"] for column in inspector.get_columns("manager_report_revisions")}
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT author_user_id FROM manager_reports WHERE id=1")) is None
        assert connection.scalar(text("SELECT actor_user_id FROM manager_report_revisions WHERE id=1")) is None
    engine.dispose()
