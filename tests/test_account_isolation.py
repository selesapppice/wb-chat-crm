from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, Chat, OrderSnapshot, ReviewSnapshot


def memory_session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return Session(engine)


def test_same_wb_chat_id_is_allowed_for_different_accounts():
    with memory_session() as session:
        session.add_all([
            Account(id="zhelezoglo", name="ИП Тестовый Б. Б.", token_env="TOKEN_A", sync_cursor="cursor-a"),
            Account(id="pobeda", name="ИП Учебный В. В.", token_env="TOKEN_B", sync_cursor="cursor-b"),
        ])
        session.flush()
        session.add_all([
            Chat(account_id="zhelezoglo", wb_chat_id="same-chat", buyer_name="Марина"),
            Chat(account_id="pobeda", wb_chat_id="same-chat", buyer_name="Алёна"),
        ])
        session.commit()

        chats = session.query(Chat).order_by(Chat.account_id).all()
        assert len(chats) == 2
        assert {chat.buyer_name for chat in chats} == {"Марина", "Алёна"}
        assert session.get(Account, "zhelezoglo").sync_cursor == "cursor-a"
        assert session.get(Account, "pobeda").sync_cursor == "cursor-b"


def test_duplicate_chat_inside_one_account_is_rejected():
    with memory_session() as session:
        session.add(Account(id="pobeda", name="ИП Учебный В. В.", token_env="TOKEN_B"))
        session.flush()
        session.add_all([
            Chat(account_id="pobeda", wb_chat_id="duplicate", buyer_name="Один"),
            Chat(account_id="pobeda", wb_chat_id="duplicate", buyer_name="Два"),
        ])
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
        else:
            raise AssertionError("Повторный chatID внутри одного кабинета должен блокироваться")


def test_same_rid_and_article_never_cross_account_boundary():
    with memory_session() as session:
        session.add_all([
            Account(id="zhelezoglo", name="ИП Тестовый", token_env="A"),
            Account(id="pobeda", name="ИП Учебный", token_env="B"),
        ])
        session.flush()
        session.add_all([
            OrderSnapshot(account_id="zhelezoglo", rid="same-rid", nm_id="same-nm", order_id="order-z"),
            OrderSnapshot(account_id="pobeda", rid="same-rid", nm_id="same-nm", order_id="order-p"),
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="feedback-z", rid="same-rid", nm_id="same-nm"),
            ReviewSnapshot(account_id="pobeda", feedback_id="feedback-p", rid="same-rid", nm_id="same-nm"),
        ])
        session.commit()

        order = session.query(OrderSnapshot).filter_by(account_id="pobeda", rid="same-rid").one()
        review = session.query(ReviewSnapshot).filter_by(account_id="pobeda", rid=order.rid).one()
        assert order.order_id == "order-p"
        assert review.feedback_id == "feedback-p"

