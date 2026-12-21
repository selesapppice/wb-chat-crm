from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, Chat, ChatNote


def test_notes_remain_scoped_to_exact_account_and_chat():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all([Account(id="a", name="A", token_env="A"), Account(id="b", name="B", token_env="B")])
        session.flush()
        first = Chat(account_id="a", wb_chat_id="same")
        second = Chat(account_id="b", wb_chat_id="same")
        session.add_all([first, second])
        session.flush()
        session.add(ChatNote(account_id="a", chat_id=first.id, text="only A"))
        session.commit()
        assert session.scalar(select(ChatNote).where(ChatNote.account_id == "a")).text == "only A"
        assert session.scalar(select(ChatNote).where(ChatNote.account_id == "b")) is None
