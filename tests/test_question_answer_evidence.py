from datetime import datetime, timedelta, timezone
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from app.database import Base
from app.models import Account
from app.question_repository import QuestionSnapshot, merge_question_fields, question_fields
from app.question_answer_evidence import answer_state, answer_state_sql
from app.internal_adapters import _apply_questions
from app.analytics_overview import overview, overview_records, Window
from app.question_catalog import conditions, question_page

NOW=datetime(2026,12,7,9,tzinfo=timezone.utc)

def test_capture_without_answer_is_unknown_until_confirmed():
    engine=create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id="zhelezoglo",name="Z",token_env="TEST"));db.commit()
        raw={"data":{"questions":[{"id":"q","createdDate":NOW.isoformat(),
                                  "questionInfo":{"text":"Question"},"productInfo":{"nmId":123}}]}}
        _apply_questions(db,"zhelezoglo",raw,NOW);db.commit()
        row=db.scalar(select(QuestionSnapshot))
        assert not row.is_answered and answer_state(row)=="unknown"
        assert db.scalar(select(answer_state_sql()))=="unknown"
        fields=question_fields({"id":"q","text":"Question"},False)
        merge_question_fields(row,fields,NOW+timedelta(seconds=1),official=True)
        db.commit()
        assert answer_state(row)=="unanswered"
        _apply_questions(db,"zhelezoglo",raw,NOW+timedelta(seconds=2));db.commit()
        assert answer_state(row)=="unanswered"
        fields=question_fields({"id":"q","answer":{"text":"Reply"}},True)
        merge_question_fields(row,fields,NOW+timedelta(seconds=3),official=True);db.commit()
        assert answer_state(row)=="answered"
        merge_question_fields(row,question_fields({"id":"q"},False),NOW,official=True)
        assert answer_state(row)=="answered"
    engine.dispose()


def test_filters_and_analytics_partition_unknown_without_double_count():
    engine=create_engine("sqlite://");Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id="zhelezoglo",name="Z",token_env="TEST"))
        for key, fields in [("legacy",{}),("unanswered",{"answer_evidence":"unanswered"}),
                            ("answered",{"is_answered":True}),("text",{"answer_text":"Real answer"})]:
            db.add(QuestionSnapshot(account_id="zhelezoglo",question_id=key,question_created_at=NOW,**fields))
        db.commit()
        window=Window(NOW.date(),NOW.date())
        values=overview(db,["zhelezoglo"],window)["values"]
        assert [values[k] for k in ("questions","question_answered","question_unanswered","question_unknown")]==[4,2,1,1]
        assert values["question_pct"]==50
        for flag, unknown, expected in [(False,False,1),(True,False,2),(None,True,1),(None,False,4)]:
            pred=conditions(db,["zhelezoglo"],flag,"","","",None,None,unknown)
            count,_=question_page(db,pred,1,50)
            assert count==expected
    engine.dispose()


def test_migration_preserves_legacy_rows_without_inventing_evidence():
    from app.database import migrate_sqlite_schema
    engine=create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id="zhelezoglo",name="Z",token_env="TEST"))
        db.add(QuestionSnapshot(account_id="zhelezoglo",question_id="old",is_answered=False,text="Saved question"))
        db.commit()
    with engine.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE question_snapshots DROP COLUMN answer_evidence")
    migrate_sqlite_schema(engine)
    migrate_sqlite_schema(engine)
    with Session(engine) as db:
        row=db.scalar(select(QuestionSnapshot))
        assert row.text=="Saved question" and row.answer_evidence is None
        assert answer_state(row)=="unknown"
    engine.dispose()
