from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.cabinet_catalog import cabinet_directory
from app.config import Settings
from app.database import Base
from app.models import Account
from app.services import ensure_accounts


def test_directory_uses_local_settings_and_preserves_existing_names():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    cfg = Settings(_env_file=None, app_mode="demo", active_accounts="pobeda", cabinet_directory={})
    with Session(engine) as db:
        ensure_accounts(db, cfg)
        db.flush()
        db.get(Account, "pobeda").name = "Магазин «Летняя веранда»"
        ensure_accounts(db, cfg)
        assert cabinet_directory(db, {}) == [("pobeda", "Магазин «Летняя веранда»")]
        assert cabinet_directory(db, {"extra": "Отдел доставки"}) == [("extra", "Отдел доставки")]
        assert db.get(Account, "extra") is None
    engine.dispose()
