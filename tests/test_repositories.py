from datetime import timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, Chat, SyncState, utcnow
from app.repositories import AccountRepository


def test_repository_bootstrap_then_incremental_mode():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        session.add(Account(id="cab", name="Cab", token_env="TOKEN"))
        session.commit()
        repository = AccountRepository(session, "cab")
        assert repository.needs_snapshot("chat_snapshot", 15)
        session.add(Chat(account_id="cab", wb_chat_id="one", is_demo=False))
        repository.mark_snapshot_success("chat_snapshot", changed=True)
        session.commit()
        assert not repository.needs_snapshot("chat_snapshot", 15)
        assert list(repository.chats_by_wb_id()) == ["one"]


def test_stale_repository_refresh_does_not_remove_cached_data():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Account(id="cab", name="Cab", token_env="TOKEN"))
        session.add(Chat(account_id="cab", wb_chat_id="one", is_demo=False))
        session.add(SyncState(account_id="cab", source="chat_snapshot", status="success", last_sync_at=utcnow() - timedelta(minutes=16)))
        session.commit()
        repository = AccountRepository(session, "cab")
        assert repository.needs_snapshot("chat_snapshot", 15)
        assert repository.chat_count() == 1
