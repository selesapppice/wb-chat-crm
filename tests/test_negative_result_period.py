"""Results use their confirmed revision date even when their review/report is old."""
from datetime import date, datetime, timedelta
import json

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, Chat, ManagerReport, ManagerReportRevision, ReviewSnapshot, ReviewVersion
from app.reporting import report_summary


def test_old_negative_results_use_confirmation_day_and_no_duplicate_method():
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    account = 'zhelezoglo'
    day = date(2026, 12, 8)
    with Session(engine) as db:
        db.add(Account(id=account, name='Synthetic', token_env='TEST'))
        for i in range(1, 4):
            db.add(Chat(id=i, account_id=account, wb_chat_id=str(i)))
            db.add(ReviewSnapshot(account_id=account, feedback_id=str(i), rating=2,
                                  review_created_at=datetime(2026, 11, 1)))
        db.flush()
        # Two reports point at one negative review; a third has no dated history.
        for i, feedback in ((1, '1'), (2, '1'), (3, '3')):
            db.add(ManagerReport(id=i, account_id=account, chat_id=i, report_date=date(2026, 11, 1),
                                 status='complete', negative_result='deleted', review_feedback_id=feedback))
        db.flush()
        for i, hour, result in ((1, 8, 'deleted'), (2, 9, 'supplemented')):
            db.add(ManagerReportRevision(account_id=account, report_id=i, event='report_edited',
                created_at=datetime(2026, 12, 8, hour), changes_json=json.dumps({k: {'after': v} for k, v in
                    dict(status='complete', negative_result=result, review_feedback_id='1').items()})))
        db.commit()
        data = report_summary(db, account, day, day)
        assert data['completed'] == 0  # Old report dates remain old.
        assert data['negative'] == {'supplemented': 1}
        assert data['negative_summary'] == dict(all=0, handled=1, covered=1, remaining=0,
                                                incoming_covered=0, undated_outcomes=1, percent=None)
        assert data['negative_trend'] == [dict(week_start='2026-12-07', incoming=0, covered_reported=1)]
        records = report_summary(db, account, day, day, negative_group='covered', negative_page=1)
        assert records['total'] == 1
        assert records['items'][0]['day'] == day.isoformat()
        assert records['items'][0]['feedback_id'] == '1'
        assert report_summary(db, account, day + timedelta(days=1), day + timedelta(days=1))['negative_summary']['covered'] == 0
        assert report_summary(db, account)['negative_summary']['covered'] == 2  # Legacy visible all-time only.
    engine.dispose()


def test_generated_result_waits_for_dated_wb_proof_and_does_not_revive_older_method():
    from app.staff_work import confirmed_work
    from app.negative_events import backfill_negative_events
    from datetime import timezone
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    a = 'zhelezoglo'
    old_seen, first, declared, proof = [datetime(2026, 12, day, 8) for day in (1, 2, 3, 4)]
    with Session(engine) as db:
        db.add(Account(id=a, name='Synthetic', token_env='TEST'))
        db.add(Chat(id=1, account_id=a, wb_chat_id='1'))
        old = ReviewSnapshot(account_id=a, feedback_id='old', nm_id='123', rating=1,
                             review_created_at=old_seen, first_seen_at=old_seen, last_seen_at=old_seen)
        new = ReviewSnapshot(account_id=a, feedback_id='new', nm_id='123', rating=5,
                             review_created_at=first, first_seen_at=first, last_seen_at=proof,
                             status_code='visible', status_explicit=True, status_observed_at=proof)
        db.add_all([old, new]); db.flush()
        db.add_all([ReviewVersion(review_id=new.id, content_hash='first', rating=2, status='visible', captured_at=first),
                    ReviewVersion(review_id=new.id, content_hash='positive', rating=5, status='visible', captured_at=proof)])
        db.add(ManagerReport(id=1, account_id=a, chat_id=1, report_date=old_seen.date(), status='complete',
                             review_feedback_id='old', replacement_feedback_id='new', negative_result='generated'))
        db.flush()
        def revision(report_id, stamp, result):
            db.add(ManagerReportRevision(account_id=a, report_id=report_id, event='report_edited', created_at=stamp,
                changes_json=json.dumps({k: {'after': v} for k, v in dict(status='complete', negative_result=result,
                   review_feedback_id='old', replacement_feedback_id='new').items()})))
        revision(1, declared, 'generated')
        db.flush(); backfill_negative_events(db); db.commit()
        assert report_summary(db, a, declared.date(), declared.date())['negative_summary']['covered'] == 0
        data = report_summary(db, a, proof.date(), proof.date())
        assert data['negative_summary']['covered'] == 1
        item, = report_summary(db, a, proof.date(), proof.date(), negative_group='covered', negative_page=1)['items']
        assert item['day'] == proof.date().isoformat()
        start = proof.replace(hour=0, tzinfo=timezone.utc) - timedelta(hours=3)
        facts = confirmed_work(db, [a], start, start + timedelta(days=1))
        assert facts.covered == {(a, 'review', 'old')}
        assert facts.latest[a, 'review', 'old']['at'] == proof.replace(tzinfo=timezone.utc)
        # A later poll must not shift proof to today.
        new.last_seen_at = proof + timedelta(days=3); db.commit()
        assert report_summary(db, a, proof.date(), proof.date())['negative_summary']['covered'] == 1
        # A newer declared method wins even if proof of an older method arrives later.
        db.add(Chat(id=2, account_id=a, wb_chat_id='2')); db.flush()
        db.add(ManagerReport(id=2, account_id=a, chat_id=2, report_date=old_seen.date(), status='complete',
                             review_feedback_id='old', negative_result='deleted')); db.flush()
        revision(2, declared + timedelta(hours=1), 'deleted'); db.commit()
        assert report_summary(db, a, proof.date(), proof.date())['negative_summary']['covered'] == 0
        assert not confirmed_work(db, [a], start, start + timedelta(days=1)).covered
    engine.dispose()


def test_staff_counts_pair_once_and_latest_unresolved_revokes_old_result():
    from app.staff_work import confirmed_work
    from app.negative_events import backfill_negative_events
    from app.report_attribution import ReportAttribution
    a = 'zhelezoglo'
    engine = create_engine('sqlite://'); Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id=a, name='Synthetic', token_env='TEST'))
        for i, own, parent in ((1, 'original', None), (2, 'child', 'original')):
            db.add(Chat(id=i, account_id=a, wb_chat_id=str(i)))
            db.add(ReviewSnapshot(account_id=a, feedback_id=own, rating=1, nm_id='123',
                                  review_created_at=datetime(2026, 12, 1),
                                  raw_json=json.dumps({'parentFeedbackId': parent})))
            db.add(ManagerReport(id=i, account_id=a, chat_id=i, report_date=date(2026, 12, 1),
                                 review_feedback_id=own, negative_result='deleted', status='complete'))
            db.add(ManagerReportRevision(account_id=a, report_id=i, event='report_edited',
                created_at=datetime(2026, 12, 8, i), changes_json=json.dumps({k: {'after': v} for k, v in
                    dict(status='complete', negative_result='deleted', review_feedback_id=own).items()})))
        db.flush(); backfill_negative_events(db); db.commit()
        work = confirmed_work(db, [a])
        assert work.covered == {(a, 'review', 'original')}
        assert len([key for key in work.latest if key[1] == 'review']) == 1
        db.add(ManagerReportRevision(account_id=a, report_id=2, event='report_edited',
            created_at=datetime(2026, 12, 8, 3), changes_json=json.dumps({'negative_result': {'after': 'unresolved'}})))
        db.get(ManagerReport, 2).negative_result = 'unresolved'; db.commit()
        assert not confirmed_work(db, [a]).covered
        reports = list(db.query(ManagerReport))
        credit = ReportAttribution(db, [a])
        assert not credit.unique_outcomes(db, reports, {(a, 'original'), (a, 'child')},
                                          key_map={(a, 'child'): (a, 'original')})
    engine.dispose()
