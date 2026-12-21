"""Offline API checks for shared and personal quick replies (CHAT-05)."""

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import main as main_module
from app.database import Base, migrate_sqlite_schema
from app.models import Account, ReplyTemplate


def test_existing_templates_keep_chat_kind_on_upgrade():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE reply_templates (id INTEGER PRIMARY KEY, title TEXT)")
        conn.exec_driver_sql("INSERT INTO reply_templates VALUES (1, 'Existing')")
    migrate_sqlite_schema(engine)
    migrate_sqlite_schema(engine)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT id, title, kind FROM reply_templates").one() == (1, "Existing", "chat")


def test_reply_template_scopes_permissions_and_idempotency(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'templates.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(main_module, "SessionLocal", sessions)
    monkeypatch.setattr(main_module, "auth_session_factory", sessions)

    def test_db():
        with sessions() as db:
            yield db

    main_module.app.dependency_overrides[main_module.get_db] = test_db
    try:
        with sessions() as db:
            db.add_all([
                Account(id="zhelezoglo", name="Железогло", token_env="TEST_Z"),
                Account(id="darashina", name="Дарашина", token_env="TEST_D"),
            ])
            db.commit()

        manager = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        path = "/api/reply-templates/zhelezoglo"
        before_setup = manager.get(path)
        assert before_setup.status_code == 200
        assert before_setup.json() == {"templates": [], "authenticated": False, "can_manage_shared": False}
        assert manager.post(path, json={"scope": "personal", "title": "x", "text": "x", "client_key": "pre"}).status_code == 403

        assert manager.post("/api/auth/setup", json={"login": "boss", "display_name": "Руководитель",
                                                     "password": "long-secret-password"}).status_code == 201
        for login in ("alice", "bob"):
            assert manager.post("/api/auth/users", json={"login": login, "display_name": login,
                                                         "password": f"{login}-secret-password", "role": "employee"}).status_code == 201

        alice = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        bob = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        for client, login in ((alice, "alice"), (bob, "bob")):
            assert client.post("/api/auth/login", json={"login": login,
                                                        "password": f"{login}-secret-password"}).status_code == 200

        def create(client, scope, key):
            return client.post(path, json={"scope": scope, "title": key, "text": f"Ответ {key}",
                                           "client_key": key})

        department = create(manager, "department", "dept-1")
        cabinet = create(manager, "cabinet", "cab-1")
        personal = create(alice, "personal", "own-1")
        assert all(response.status_code == 200 for response in (department, cabinet, personal))
        assert department.json()["can_manage"] is True
        assert cabinet.json()["account_id"] == "zhelezoglo"
        assert personal.json()["can_manage"] is True

        repeated = create(alice, "personal", "own-1")
        assert repeated.status_code == 200
        assert repeated.json()["id"] == personal.json()["id"]
        assert alice.post(path, json={"scope": "personal", "title": "Изменено", "text": "Другой ответ",
                                      "client_key": "own-1"}).status_code == 409
        with sessions() as db:
            assert db.scalar(select(func.count()).select_from(ReplyTemplate)) == 3

        assert create(alice, "department", "forbidden-dept").status_code == 403
        assert create(alice, "cabinet", "forbidden-cab").status_code == 403
        assert alice.delete(f"{path}/{cabinet.json()['id']}").status_code == 403
        assert bob.delete(f"{path}/{personal.json()['id']}").status_code == 403
        assert alice.delete(f"{path}/{personal.json()['id']}").status_code == 200
        personal = create(alice, "personal", "own-2")
        assert personal.status_code == 200

        def visible(client, account="zhelezoglo"):
            response = client.get(f"/api/reply-templates/{account}")
            assert response.status_code == 200
            return {row["id"]: row for row in response.json()["templates"]}

        alice_rows = visible(alice)
        bob_rows = visible(bob)
        assert set(alice_rows) == {department.json()["id"], cabinet.json()["id"], personal.json()["id"]}
        assert set(bob_rows) == {department.json()["id"], cabinet.json()["id"]}
        assert bob_rows[department.json()["id"]]["can_manage"] is False
        assert set(visible(bob, "darashina")) == {department.json()["id"]}
        assert set(visible(alice, "darashina")) == {department.json()["id"], personal.json()["id"]}
        question = {"scope": "cabinet", "kind": "question", "title": "Сборка", "text": "Инструкция в комплекте.",
                    "client_key": "question-cabinet-1"}
        created = manager.post(path, json=question)
        assert created.status_code == 200
        template_id = created.json()["id"]
        assert manager.post(path, json=question).json()["id"] == template_id
        assert manager.post(path, json={**question, "kind": "chat"}).status_code == 409
        assert alice.post(path, json={**question, "client_key": "another"}).status_code == 403
        assert manager.post(path, json={**question, "scope": "department"}).status_code == 422
        assert [row["id"] for row in alice.get(path + "?kind=question").json()["templates"]] == [template_id]
        refund = {**question, "kind": "return", "title": "Возврат", "client_key": "claim-template"}
        refund_id = manager.post(path, json=refund).json()["id"]
        assert [row["id"] for row in alice.get(path + "?kind=return").json()["templates"]] == [refund_id]
        assert not alice.get("/api/reply-templates/darashina?kind=return").json()["templates"]
        assert manager.post(path, json={**refund, "scope": "department"}).status_code == 422
        assert manager.delete(f"{path}/{refund_id}?kind=question").status_code == 404
        assert refund_id not in visible(alice)
        assert not alice.get("/api/reply-templates/darashina?kind=question").json()["templates"]
        assert template_id not in visible(manager)
        assert manager.delete(f"{path}/{template_id}").status_code == 404
        assert manager.delete(f"/api/reply-templates/darashina/{template_id}?kind=question").status_code == 404
        assert manager.delete(f"{path}/{template_id}?kind=question").status_code == 200
        assert manager.delete(f"{path}/{cabinet.json()['id']}").status_code == 200
        assert cabinet.json()["id"] not in visible(bob)
        assert TestClient(main_module.app, base_url="http://127.0.0.1:8810").get(path).status_code == 401
    finally:
        main_module.app.dependency_overrides.pop(main_module.get_db, None)
        engine.dispose()
