from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.database import Base
from app.internal_adapters import _apply_questions
from app.models import Account, Chat, ReviewSnapshot
from app.navigation_counts import saved_chat_counts, saved_read_counts
from app.question_repository import QuestionSnapshot


def test_counts_use_explicit_marks_for_each_account():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all(Account(id=name, name=name, token_env=name) for name in ("first", "second", "empty"))
        db.flush()
        values = ['{"wasViewed":false}', '{"wasViewed":true}', '{"wasViewed":0}',
                  '{"wasViewed":null}', '{"wasViewed":"false"}', '{}', 'invalid']
        db.add_all(ReviewSnapshot(account_id="first", feedback_id=str(i), raw_json=value)
                   for i, value in enumerate(values))
        db.add(ReviewSnapshot(account_id="second", feedback_id="0", raw_json='{"wasViewed":true}'))
        db.add_all(QuestionSnapshot(account_id="first", question_id=str(i), was_viewed=mark)
                   for i, mark in enumerate((True, False, None)))
        db.add_all([
            Chat(account_id="first", wb_chat_id="a", unread=3),
            Chat(account_id="first", wb_chat_id="b", unread=4, is_demo=True),
            Chat(account_id="second", wb_chat_id="a", unread=2),
        ])
        db.flush()
        assert saved_chat_counts(db, ["second", "first", "empty"], include_demo=False) == {
            "first": (1, 3), "second": (1, 2), "empty": (0, 0),
        }
        assert saved_chat_counts(db, ["first"], include_demo=True)["first"] == (2, 7)
        result = saved_read_counts(db, ["second", "first", "empty"])
        assert result["first"]["reviews"] == {"unread": 1, "known": 2, "total": 7}
        assert result["first"]["questions"] == {"unread": 1, "known": 2, "total": 3}
        assert result["second"]["reviews"] == {"unread": 0, "known": 1, "total": 1}
        assert result["empty"]["reviews"] == {"unread": 0, "known": 0, "total": 0}
        assert saved_read_counts(db, []) == {}


def test_review_read_mark_change_is_not_hidden_by_cache():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id="first", name="first", token_env="first"))
        db.flush()
        review = ReviewSnapshot(account_id="first", feedback_id="1", raw_json='{"wasViewed":false}')
        db.add(review)
        db.flush()
        assert saved_read_counts(db, ["first"])["first"]["reviews"]["unread"] == 1
        review.raw_json = '{"wasViewed":true}'
        db.flush()
        assert saved_read_counts(db, ["first"])["first"]["reviews"] == {"unread": 0, "known": 1, "total": 1}


def test_old_question_capture_keeps_current_read_mark_and_date():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = datetime.now(timezone.utc)
    with Session(engine) as db:
        db.add(Account(id="first", name="first", token_env="first"))
        db.flush()
        def capture(mark, at):
            payload = {"data": {"questions": [{"id": "q1", "wasViewed": mark}]}}
            _apply_questions(db, "first", payload, at)
            db.flush()
        capture(True, now)
        capture(False, now - timedelta(days=1))
        capture(None, now + timedelta(hours=1))
        row = db.scalar(select(QuestionSnapshot))
        assert row.was_viewed is True
        assert row.last_seen_at.replace(tzinfo=timezone.utc) == now + timedelta(hours=1)
