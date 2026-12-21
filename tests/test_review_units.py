import json
from datetime import date, datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, ReviewSnapshot
from app.review_units import review_units


def test_confirmed_pairs_are_one_unit_but_conflicts_and_other_cabinets_are_not():
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        for account in ('a', 'b'):
            db.add(Account(id=account, name=account, token_env='TEST'))
        for account, own, parent, article in (
            ('a', 'original', None, '123'), ('a', 'supplement', 'original', '123'),
            ('b', 'original', None, '123'), ('b', 'supplement', 'original', '456'),
            ('a', 'unlinked', 'missing', '123'),
        ):
            db.add(ReviewSnapshot(account_id=account, feedback_id=own, nm_id=article,
                                  raw_json=json.dumps({'parentFeedbackId': parent})))
        db.commit()
        units = {(a.account_id, a.feedback_id, b.feedback_id, c is not None)
                 for a, b, c in review_units(db, ['a', 'b'])}
        assert units == {('a', 'original', 'supplement', True),
                         ('a', 'unlinked', 'unlinked', False),
                         ('b', 'original', 'original', False),
                         ('b', 'supplement', 'supplement', False)}
        from app.analytics_overview import _reviews
        facts = list(_reviews(db, ['a', 'b']))
        assert sum('reviews' in f.tags for f in facts) == 4
        assert sum('review_supplements' in f.tags for f in facts) == 1
        detail = next(f for f in facts if 'review_supplements' in f.tags)
        assert detail.source_id == 'supplement' and detail.account == 'a'
        assert 'feedback_id=supplement' in detail.display({'a': 'A'})['href']
    engine.dispose()


def test_original_date_and_current_rating_match_across_analytics():
    from app.analytics_overview import overview, overview_records, Window
    from app.product_analytics import _review_facts
    from app.workspace_modules import workspace_analytics

    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        account = 'zhelezoglo'
        db.add(Account(id=account, name='Synthetic', token_env='TEST'))
        original = ReviewSnapshot(account_id=account, feedback_id='first', nm_id='123',
                                  rating=1, review_created_at=datetime(2026, 11, 1),
                                  seller_answer_text='Old answer', raw_json='{}')
        child = ReviewSnapshot(account_id=account, feedback_id='later', nm_id='123',
                               rating=5, review_created_at=datetime(2026, 12, 1),
                               raw_json=json.dumps({'parentFeedbackId': 'first'}))
        db.add_all([original, child])
        db.commit()
        november = Window(date(2026, 11, 1), date(2026, 11, 30))
        december = Window(date(2026, 12, 1), date(2026, 12, 31))
        old = overview(db, [account], november)['values']
        new = overview(db, [account], december)['values']
        assert (old['reviews'], old['average'], old['review_supplements']) == (1, 5, 0)
        assert (new['reviews'], new['average'], new['review_supplements']) == (0, None, 1)
        # A reply on the original does not prove a reply on the current supplement.
        assert old['review_answered'] == 0
        assert overview_records(db, [account], november, 'reviews', 1, 20)['items'][0]['source_id'] == 'first'
        assert overview_records(db, [account], december, 'review_supplements', 1, 20)['items'][0]['source_id'] == 'later'
        product = [f for f in _review_facts(db, [account]) if f.kind == 'review']
        assert len(product) == 1 and (product[0].day, product[0].rating) == (date(2026, 11, 1), 5)
        saved = workspace_analytics(db, account)['counts']
        assert (saved['reviews_saved'], saved['review_supplements'], saved['average_saved_rating']) == (1, 1, 5)
        child.rating = None
        db.commit()
        # Unknown current rating is not replaced with the old rating for display.
        assert overview(db, [account], november)['values']['average'] is None
    engine.dispose()


def test_two_outcomes_on_original_and_supplement_count_once():
    from app.models import Chat, ManagerReport, ManagerReportRevision
    from app.reporting import report_summary

    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        account = 'zhelezoglo'
        db.add(Account(id=account, name='Synthetic', token_env='TEST'))
        for i, feedback in enumerate(('first', 'later'), 1):
            db.add(Chat(id=i, account_id=account, wb_chat_id=str(i)))
            db.add(ReviewSnapshot(account_id=account, feedback_id=feedback, nm_id='123', rating=2,
                review_created_at=datetime(2026, 11, i),
                raw_json=json.dumps({'parentFeedbackId': 'first'} if i == 2 else {})))
            db.add(ManagerReport(id=i, account_id=account, chat_id=i, status='complete',
                report_date=date(2026, 11, i), review_feedback_id=feedback, negative_result='supplemented'))
            db.add(ManagerReportRevision(account_id=account, report_id=i, event='report_edited',
                created_at=datetime(2026, 12, 8, i), changes_json=json.dumps({
                    key: {'after': value} for key, value in dict(status='complete',
                        review_feedback_id=feedback, negative_result='supplemented').items()})))
        db.commit()
        data = report_summary(db, account, date(2026, 12, 8), date(2026, 12, 8))
        assert data['negative_summary']['covered'] == 1
        assert data['negative_summary']['handled'] == 1
        detail = report_summary(db, account, date(2026, 12, 8), date(2026, 12, 8),
                                negative_group='covered', negative_page=1)
        assert detail['total'] == 1 and detail['items'][0]['feedback_id'] == 'first'
        assert report_summary(db, account)['reviews']['saved'] == 1
    engine.dispose()


def test_sparse_supplement_keeps_confirmed_product_but_not_old_rating():
    from app.product_analytics import _review_facts

    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id='a', name='Synthetic', token_env='TEST'))
        db.add_all([
            ReviewSnapshot(account_id='a', feedback_id='first', nm_id='123', rating=1,
                review_created_at=datetime(2026, 11, 1), raw_json=json.dumps({
                    'productDetails': {'productName': 'Lamp', 'subjectName': 'Lighting'}})),
            ReviewSnapshot(account_id='a', feedback_id='later', nm_id=None, rating=None,
                review_created_at=datetime(2026, 12, 1),
                raw_json=json.dumps({'parentFeedbackId': 'first'})),
            ReviewSnapshot(account_id='a', feedback_id='unlinked', nm_id=None, rating=2,
                review_created_at=datetime(2026, 12, 2), raw_json='{}'),
        ])
        db.commit()
        facts = list(_review_facts(db, ['a']))
        linked = [f for f in facts if f.ids['feedback_id'] == 'first']
        assert {f.kind for f in linked} == {'review', 'negative'}
        assert all((f.article, f.name, f.category) == ('123', 'Lamp', 'Lighting') for f in linked)
        assert next(f for f in linked if f.kind == 'review').rating is None
        assert all(f.article is None and f.name is None for f in facts if f.ids['feedback_id'] == 'unlinked')
    engine.dispose()
