"""Chat participation and the final report result have different owners."""

import json
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, Chat, ManagerReport, ManagerReportRevision, Message, User
from app.report_attribution import ReportAttribution
from app.staff_analytics import staff_metrics


ACCOUNT = "zhelezoglo"
DAY = date(2026, 12, 4)
# 23:59 in Moscow. The next minute starts a new report day.
CLOSE = datetime(2026, 12, 4, 20, 59, tzinfo=timezone.utc)


@pytest.fixture
def case():
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        with Session(engine, expire_on_commit=False) as db:
            db.add(Account(id=ACCOUNT, name="Пилот", token_env="TEST"))
            for uid in (1, 2, 3):
                db.add(User(id=uid, login=f"operator-{uid}", display_name=f"Сотрудник {uid}",
                            role="employee", password_salt="-", password_hash="-"))
            db.add(Chat(id=1, account_id=ACCOUNT, wb_chat_id="shared", is_demo=False))
            report = ManagerReport(account_id=ACCOUNT, chat_id=1, author_user_id=1,
                                   report_date=DAY, status="draft")
            db.add(report)
            db.flush()
            revision(db, report, 1, -10, "report_created", status="draft")
            db.commit()
            yield db, report
    finally:
        engine.dispose()


def revision(db, report, uid, minutes, event="report_edited", **fields):
    changes = {key: {"before": None if event == "report_created" else getattr(report, key),
                     "after": value} for key, value in fields.items()}
    for key, value in fields.items():
        setattr(report, key, value)
    db.add(ManagerReportRevision(report_id=report.id, account_id=ACCOUNT, actor_user_id=uid,
                                 created_at=CLOSE + timedelta(minutes=minutes), event=event,
                                 changes_json=json.dumps(changes)))


def reply(db, uid, minutes, status="sent"):
    db.add(Message(account_id=ACCOUNT, chat_id=1, sender="seller", actor_user_id=uid,
                   wb_event_id=f"local-{ACCOUNT}-1-{uid}-{minutes}", delivery_status=status,
                   occurred_at=CLOSE + timedelta(minutes=minutes)))


def test_both_participants_get_credit_once_and_only_manual_closer_gets_result(case):
    db, report = case
    reply(db, 1, -5)
    reply(db, 1, -4)
    reply(db, 2, -3)
    revision(db, report, 2, 0, status="complete")
    revision(db, report, 3, 1, comment="Уточнение")
    reply(db, 1, 2)
    revision(db, report, 3, 3, "report_follow_up_completed")
    db.commit()

    stats = staff_metrics(db, [ACCOUNT])
    assert stats["totals"]["chat"] == stats["totals"]["total"] == 1
    assert stats["totals"]["chat_participations"] == stats["totals"]["chat_completions"] == 1
    people = {row["employee_id"]: row for row in stats["employees"]}
    assert people[1]["chat_participations"] == people[2]["chat_participations"] == 1
    assert people[2]["chat_completions"] == 1 and people[1]["chat_completions"] == 0
    assert sum(row["chat_completions"] for row in people.values()) == 1
    assert sum(row["chat_participations"] for row in people.values()) == 2
    assert ReportAttribution(db, [ACCOUNT]).report_worker(report) == 2

    participants = staff_metrics(db, [ACCOUNT], measure="participation")
    assert participants["total_items"] == 1
    assert sorted(participants["items"][0]["employee_ids"]) == [1, 2]
    for uid in (1, 2, 3):
        personal = staff_metrics(db, [ACCOUNT], measure="participation", employee_id=uid)
        assert personal["total_items"] == (1 if uid in (1, 2) else 0)
    results = staff_metrics(db, [ACCOUNT], measure="completion")
    assert results["total_items"] == 1 and results["items"][0]["employee_ids"] == [2]
    assert not staff_metrics(db, [ACCOUNT], measure="completion", employee_id=1)["items"]


def test_reopening_and_recompletion_respect_historical_cutoff(case):
    db, report = case
    reply(db, 2, -2)
    revision(db, report, 2, 0, status="complete")
    revision(db, report, 1, 1, status="draft")
    db.commit()
    assert staff_metrics(db, [ACCOUNT], measure="completion")["total_items"] == 0
    assert ReportAttribution(db, [ACCOUNT]).report_worker(report) == report.author_user_id
    revision(db, report, 1, 2, status="complete")
    db.commit()

    today = staff_metrics(db, [ACCOUNT], measure="completion")
    assert today["total_items"] == 1 and today["items"][0]["employee_ids"] == [1]
    assert ReportAttribution(db, [ACCOUNT]).report_worker(report) == 1
    earlier = staff_metrics(db, [ACCOUNT], DAY, DAY, measure="completion")
    assert earlier["total_items"] == 1 and earlier["items"][0]["employee_ids"] == [2]
    assert ReportAttribution(db, [ACCOUNT], through=DAY).report_worker(report) == 2
    tomorrow = DAY + timedelta(days=1)
    assert staff_metrics(db, [ACCOUNT], tomorrow, tomorrow, measure="participation")["total_items"] == 0
    assert staff_metrics(db, [ACCOUNT], tomorrow, tomorrow, measure="completion")["total_items"] == 1


def test_failed_or_simulated_replies_and_draft_edits_do_not_create_credit(case):
    db, report = case
    reply(db, 1, -3, "failed")
    reply(db, 2, -2, "simulated")
    reply(db, 3, -1, "received")
    revision(db, report, 1, 0, comment="Черновик")
    db.commit()
    totals = staff_metrics(db, [ACCOUNT])["totals"]
    assert totals["chat_participations"] == totals["chat_completions"] == 0
    for measure in ("participation", "completion"):
        assert staff_metrics(db, [ACCOUNT], measure=measure)["total_items"] == 0
