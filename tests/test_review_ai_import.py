import hashlib
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.orm import sessionmaker

from app.ai_settings import get_ai_db
from app.database import Base
from app.models import Account, ReplyActionLog, ReplyDraft, ReviewSnapshot
from app.review_ai_import import ImportedReviewSuggestion, ImportRefused, import_review_suggestion, router
from app.user_auth import Principal
from app.access_control import PRESETS
from tools import import_review_ai_suggestion as cli


CAB, WB, REC = "zhelezoglo", "wb-001", 7
DRAFT = "Спасибо за отзыв о комплекте."
STAMP = "2026-12-01 09:00:00"
API = f"/api/workspace/reviews/{CAB}/{WB}/ai-suggestion"


def make_snapshot(path):
    """Only the required genuine tables/columns, with synthetic rows and an independently calculated source version."""
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE cabinets(id INTEGER PRIMARY KEY, код TEXT);
            CREATE TABLE inbox(id INTEGER PRIMARY KEY, cabinet_id INTEGER, wb_id TEXT, вид TEXT, nm_id INTEGER,
                артикул_продавца TEXT, текст TEXT, raw TEXT, оценка INTEGER, родитель_wb_id TEXT, потомок_wb_id TEXT);
            CREATE TABLE audit_log(id INTEGER PRIMARY KEY, cabinet_id INTEGER, когда TEXT, сущность TEXT, ключ TEXT,
                действие TEXT, ключ_идемпотентности TEXT, запрос TEXT, ответ TEXT, успех INTEGER);
        """)
        for cid, name, rid in [(1, CAB, REC), (2, "darashina", 8)]:
            db.execute("INSERT INTO cabinets VALUES (?,?)", (cid, name))
            db.execute("INSERT INTO inbox VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                rid, cid, WB, "feedback", 321, "артикул", "Комплект", '{"pros":"Удобно","cons":"Мятый угол"}', 3, None, None))
            source = ["public-answer-source-v1", cid, name, WB, "feedback", 321, "артикул",
                      "Комплект\nДостоинства: Удобно · Недостатки: Мятый угол", 3, None, None]
            stamp = hashlib.sha256(json.dumps(source, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
            db.execute("INSERT INTO audit_log VALUES (?,?,?,?,?,?,?,?,?,?)", (
                cid, cid, STAMP, "inbox", WB, "черновик агента", f"job-{cid}", json.dumps({"review_version": stamp}),
                json.dumps({"текст": DRAFT if cid == 1 else "Совет другого кабинета", "трассировка": "Скрытые данные"}), 1))


@pytest.fixture
def local(tmp_path, monkeypatch):
    snapshot = tmp_path / "source.sqlite"
    make_snapshot(snapshot)
    engine = create_engine(f"sqlite:///{tmp_path / 'crm.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as db:
        for name in (CAB, "darashina"):
            db.add(Account(id=name, name=name, token_env="TEST"))
            db.add(ReviewSnapshot(account_id=name, feedback_id=WB, nm_id="321", rating=3, current_text="Комплект",
                                  current_pros="Удобно", current_cons="Мятый угол"))
    app = FastAPI()
    app.include_router(router)
    actor = SimpleNamespace(role="employee", permissions=None)

    @app.middleware("http")
    async def auth(request: Request, call_next):
        request.state.auth_user = Principal(1, "tester", "Тест", actor.role,
                                            permissions=PRESETS[actor.role] if actor.permissions is None else actor.permissions)
        return await call_next(request)

    def database():
        with factory() as db:
            yield db

    app.dependency_overrides[get_ai_db] = database
    monkeypatch.setattr(cli, "SessionLocal", factory)
    monkeypatch.setattr(cli, "engine", engine)
    with TestClient(app) as client:
        yield snapshot, factory, client, actor
    engine.dispose()


def test_cli_import_is_exact_separate_idempotent_and_drops_stale_suggestion(local, capsys):
    snapshot, factory, client, actor = local
    before = snapshot.read_bytes()
    assert client.get(API).json() == {"suggestion": None}
    args = ["--snapshot", str(snapshot), "--account-id", CAB, "--feedback-id", WB, "--rec-id", str(REC)]
    cli.main(args)
    first = client.get(API).json()["suggestion"]
    assert first["text"] == DRAFT and first["source"] == "external_crm_snapshot" and first["rec_id"] == REC
    assert first["generated_at"] is None and first["source_recorded_at"].startswith("2026-12-01T09:00:00")
    assert first["imported_at"] and len(first["suggestion_id"]) == 64 and "Скрытые данные" not in repr(first)
    cli.main(args)
    assert client.get(API).json()["suggestion"] == first and snapshot.read_bytes() == before
    assert DRAFT not in capsys.readouterr().out
    assert client.get(API.replace(CAB, "darashina")).json() == {"suggestion": None}
    actor.role = "developer"
    assert client.get(API).status_code == 403
    actor.role, actor.permissions = "manager", frozenset({"chats"})
    assert client.get(API).status_code == 403  # A manager account without the Reviews section.
    actor.role, actor.permissions = "manager", None
    with factory.begin() as db:
        assert db.scalar(select(func.count()).select_from(ImportedReviewSuggestion)) == 1
        assert db.scalar(select(func.count()).select_from(ReplyDraft)) == 0
        assert db.scalar(select(func.count()).select_from(ReplyActionLog)) == 0
        db.scalar(select(ReviewSnapshot).where(ReviewSnapshot.account_id == CAB)).current_cons = "Новые сведения"
    assert client.get(API).json() == {"suggestion": None}


def _update(path, sql, args=()):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(sql, args)


def test_source_scope_current_version_and_latest_attempt(local, tmp_path):
    snapshot, factory, client, _ = local
    with factory() as db:
        with pytest.raises(ImportRefused):
            import_review_suggestion(db, snapshot, "darashina", WB, REC)
        with pytest.raises(ImportRefused):
            import_review_suggestion(db, snapshot, CAB, "unknown", REC)
        older = tmp_path / "old.sqlite"
        older.write_bytes(snapshot.read_bytes())
        import_review_suggestion(db, snapshot, CAB, WB, REC)
        _update(snapshot, """INSERT INTO audit_log SELECT 3,1,'2026-12-02 09:00','inbox',ключ,
                 'черновик агента: генерация','new-key',запрос,NULL,0 FROM audit_log WHERE id=1""")
        assert import_review_suggestion(db, snapshot, CAB, WB, REC)["state"] == "pending"
        assert client.get(API).json() == {"suggestion": None}
        with pytest.raises(ImportRefused):
            import_review_suggestion(db, older, CAB, WB, REC)
        _update(snapshot, "UPDATE audit_log SET действие='черновик агента', успех=1, ответ=? WHERE id=3",
                (json.dumps({"текст": "Новая версия"}),))
        assert import_review_suggestion(db, snapshot, CAB, WB, REC)["state"] == "ready"
        assert client.get(API).json()["suggestion"]["text"] == "Новая версия"


@pytest.mark.parametrize("change", [
    "UPDATE audit_log SET запрос='{}' WHERE id=1",
    "UPDATE audit_log SET запрос='{\"review_version\":\"different\"}' WHERE id=1",
    "UPDATE audit_log SET успех=0 WHERE id=1",
    "UPDATE audit_log SET действие='черновик агента: сбой' WHERE id=1",
])
def test_unverified_or_failed_log_cannot_become_ready(local, change):
    snapshot, factory, client, _ = local
    _update(snapshot, change)
    with factory() as db:
        assert import_review_suggestion(db, snapshot, CAB, WB, REC)["state"] == "unavailable"
    assert client.get(API).json() == {"suggestion": None}


def test_refuse_nonlocal_wrong_type_or_active_database(local):
    snapshot, factory, client, _ = local
    with factory() as db:
        for path in ("//untrusted.invalid/share/a.db", "file:test?mode=ro"):
            with pytest.raises(ImportRefused):
                import_review_suggestion(db, path, CAB, WB, REC)
        _update(snapshot, "UPDATE inbox SET вид='question' WHERE id=7")
        with pytest.raises(ImportRefused):
            import_review_suggestion(db, snapshot, CAB, WB, REC)
        snapshot.with_name(snapshot.name + "-wal").touch()
        with pytest.raises(ImportRefused, match="журнала"):
            import_review_suggestion(db, snapshot, CAB, WB, REC)
    assert client.get(API).json() == {"suggestion": None}


def test_cli_preserves_unmigrated_database(local):
    snapshot, factory, _, _ = local
    with factory() as db:
        engine = db.get_bind()
    ImportedReviewSuggestion.__table__.drop(engine)
    with pytest.raises(SystemExit) as failure:
        cli.main(["--snapshot", str(snapshot), "--account-id", CAB, "--feedback-id", WB, "--rec-id", str(REC)])
    assert failure.value.code == 1
    assert not inspect(engine).has_table(ImportedReviewSuggestion.__tablename__)


def test_ambiguous_generation_job_is_rejected(local):
    snapshot, factory, _, _ = local
    _update(snapshot, "UPDATE audit_log SET ключ_идемпотентности='job-1' WHERE id=2")
    with factory() as db, pytest.raises(ImportRefused):
        import_review_suggestion(db, snapshot, CAB, WB, REC)
