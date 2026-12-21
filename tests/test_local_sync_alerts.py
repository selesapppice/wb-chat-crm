from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import infrastructure as monitor, services
from app.config import Settings
from read_cabinet_fixture import bind_fixture, fixture_token_for
from app.database import Base
from app.models import Account, InfrastructureIncident, SyncLog, utcnow


def test_database_space_and_check_gap_open_once_and_recover_separately(tmp_path, monkeypatch):
    pilot = "zhelezoglo"
    url = f"sqlite:///{tmp_path / 'synthetic.db'}"
    settings = Settings(_env_file=None, active_accounts=pilot, database_url=url, backup_enabled=False,
                        wb_token_zhelezoglo=fixture_token_for(pilot), app_mode="live", enable_internal_wb_capture=False,
                        database_warning_mib=1024, backup_directory=str(tmp_path / "backups"))
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    monkeypatch.setattr(services, "load_token", lambda *_: None)
    from app import watch_state
    watch_state.mark_watched([pilot])
    used = []
    def usage(directory):
        used.append(directory)
        return SimpleNamespace(free=100)
    monkeypatch.setattr(monitor.shutil, "disk_usage", usage)
    with factory.begin() as db:
        db.add(Account(id=pilot, name="Пилот", token_env="TEST"))
        db.add(SyncLog(account_id=pilot, status="success", started_at=utcnow() - timedelta(minutes=6),
                       finished_at=utcnow() - timedelta(minutes=5)))
    # No stale-chat alarm until the cabinet has a usable, independently bound token.
    monitor.inspect_and_record(factory, settings)
    with factory.begin() as db:
        assert db.scalar(select(InfrastructureIncident).where(InfrastructureIncident.issue_code == "chat_gap")) is None
        bind_fixture(db, pilot)
    monitor.inspect_and_record(factory, settings)
    monitor.inspect_and_record(factory, settings)
    assert tmp_path.resolve() in used
    def incidents():
        with factory() as db:
            return sorted((row.issue_code, row.resolved_at is not None)
                          for row in db.scalars(select(InfrastructureIncident))
                          if row.issue_code in {"chat_gap", "database_space"})
    assert incidents() == [("chat_gap", False), ("database_space", False)]
    with factory.begin() as db:
        status = monitor.infrastructure_status(db, settings)
        assert status["sqlite"]["low_space"] is True
        db.add(SyncLog(account_id=pilot, status="success", started_at=utcnow(), finished_at=utcnow()))
    def missing(_):
        raise OSError("unavailable")
    monkeypatch.setattr(monitor.shutil, "disk_usage", missing)
    monitor.inspect_and_record(factory, settings)
    assert incidents() == [("chat_gap", True), ("database_space", False)]
    monkeypatch.setattr(monitor.shutil, "disk_usage", lambda _: SimpleNamespace(free=1024 ** 3))
    monitor.inspect_and_record(factory, settings)
    assert incidents() == [("chat_gap", True), ("database_space", True)]
    engine.dispose()
