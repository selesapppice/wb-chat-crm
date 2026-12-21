"""Known-product scope for the Rating 2.0 F/G collector."""

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import (
    Account, Chat, ItemRatingSnapshot, OrderFeedSnapshot, ProductSnapshot,
    ReviewSnapshot, SellerFeedbackSnapshot,
)
from app.question_repository import QuestionSnapshot
from app.seller_feedback_scope import eligible_fg_articles


def test_scope_uses_explicit_account_article_fields_without_opaque_feed_ids():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([
            Account(id="zhelezoglo", name="Железогло", token_env="Z", enabled=True),
            Account(id="darashina", name="Дарашина", token_env="D", enabled=True),
            Account(id="disabled", name="Отключённый", token_env="X", enabled=False),
        ])
        db.flush()
        db.add_all([
            ProductSnapshot(account_id="zhelezoglo", nm_id="100"),
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="f1", nm_id=" 200 ", rating=5),
            QuestionSnapshot(account_id="zhelezoglo", question_id="q1", nm_id="300"),
            Chat(account_id="zhelezoglo", wb_chat_id="live", article="400", is_demo=False),
            Chat(account_id="zhelezoglo", wb_chat_id="demo", article="500", is_demo=True),
            ItemRatingSnapshot(account_id="zhelezoglo", nm_id="600", period_start="2026-01-01", period_end="2026-12-01"),
            SellerFeedbackSnapshot(account_id="zhelezoglo", nm_id="700", total_count=1, counted_count=1),
            OrderFeedSnapshot(account_id="zhelezoglo", feed_order_id="opaque", product_id_raw="999"),
            ReviewSnapshot(account_id="darashina", feedback_id="f2", nm_id="800"),
            ReviewSnapshot(account_id="disabled", feedback_id="f3", nm_id="900"),
        ])
        db.commit()

        assert eligible_fg_articles(db, "zhelezoglo") == ["100", "200", "300", "400", "600", "700"]
        assert eligible_fg_articles(db, "darashina") == ["800"]
        assert eligible_fg_articles(db, "disabled") == []
        assert eligible_fg_articles(db, "missing") == []
    engine.dispose()
