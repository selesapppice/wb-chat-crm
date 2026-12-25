from datetime import timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import CrmOwner, EcomosBinding, EcomosSession, User, UserSession, utcnow
from tools import ecomos_bind


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'crm.db').as_posix()}")
    tables = [model.__table__ for model in (User, CrmOwner, UserSession, EcomosBinding, EcomosSession)]
    Base.metadata.create_all(engine, tables=tables)
    factory = sessionmaker(engine, autoflush=False)
    monkeypatch.setattr(ecomos_bind, "SessionLocal", factory)
    with factory.begin() as db:
        for i, login in enumerate(("anna", "alex", "disabled", "owner", "totp"), start=1):
            db.add(User(id=i, login=login, display_name=login.title(), password_hash="private-hash",
                        password_salt="private-salt", role="employee", active=login != "disabled",
                        two_factor_json='{"state":"active"}' if login == "totp" else None))
        db.add(CrmOwner(singleton=1, user_id=4, claimed_via="setup"))
    yield factory
    engine.dispose()


def bind(login="anna", team=7, user=42, remove=False):
    args = ["--team-id", str(team), "--user-id", str(user), "--login", login]
    ecomos_bind.main(args + (["--remove"] if remove else []))


def test_list_normalized_bindings_and_reject_replacement(sessions, capsys):
    bind("Anna")
    bind()
    bind("alex", team=8)
    for login, user in (("alex", 42), ("anna", 43)):
        with pytest.raises(SystemExit, match="2"):
            bind(login, user=user)
    capsys.readouterr()
    ecomos_bind.main(["--list"])
    assert capsys.readouterr().out.splitlines() == [
        "team_id\tuser_id\tlogin\tactive", "7\t42\tanna\tTrue", "8\t42\talex\tTrue"]


@pytest.mark.parametrize("login", ["missing", "disabled", "owner", "totp"])
def test_bind_requires_eligible_employee(sessions, login):
    with pytest.raises(SystemExit, match="2"):
        bind(login)
    with sessions() as db:
        assert not db.scalar(select(EcomosBinding))


def test_unbind_requires_exact_match_and_revokes_only_its_sessions(sessions):
    bind()
    bind(team=8)
    with sessions.begin() as db:
        bindings = {b.team_id: b.id for b in db.scalars(select(EcomosBinding))}
        for token, team in (("one", 7), ("two", 7), ("other", 8), ("local", None)):
            db.add(UserSession(user_id=1, token_hash=token, expires_at=utcnow() + timedelta(hours=1)))
            db.flush()
            if team:
                db.add(EcomosSession(token_hash=token, binding_id=bindings[team]))
        db.get(User, 1).active = False
    with pytest.raises(SystemExit, match="2"):
        bind("alex", remove=True)
    bind(remove=True)
    with sessions() as db:
        assert list(db.scalars(select(EcomosBinding.team_id))) == [8]
        assert list(db.scalars(select(EcomosSession.token_hash))) == ["other"]
        assert {s.token_hash for s in db.scalars(select(UserSession)) if s.revoked_at} == {"one", "two"}


@pytest.mark.parametrize("argv", [[], ["--remove"], ["--list", "--remove"], ["--list", "--team-id", "7"],
                                  ["--team-id", "-1", "--login", "anna", "--user-id", "42"],
                                  ["--team-id", "7", "--login", "anna", "--user-id", str(2**63)]])
def test_invalid_arguments(sessions, argv):
    with pytest.raises(SystemExit, match="2"):
        ecomos_bind.main(argv)


def test_missing_database_is_not_created(tmp_path, monkeypatch):
    target = tmp_path / "missing.db"
    engine = create_engine(f"sqlite:///{target.as_posix()}")
    monkeypatch.setattr(ecomos_bind, "SessionLocal", sessionmaker(engine))
    with pytest.raises(SystemExit, match="2"):
        bind()
    assert not target.exists()
