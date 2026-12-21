import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, ReviewSnapshot
from app.review_f12 import F12_KEY, _newer
from app.review_units import review_units


def projection(article, *, rid=None, stamp='2026-12-01T00:00:00+00:00', **extra):
    return dict(source='seller_internal_fetch', observed_at=stamp,
                productInfo={'wbArticle': article}, feedbackInfo={}, rid=rid, **extra)


@pytest.mark.parametrize('linked', [False, True])
def test_changed_fetch_article_does_not_inherit_purchase_or_product_fields(linked):
    old = projection('123', rid='purchase-123', **({'parentFeedbackId': 'parent'} if linked else {}))
    old['productInfo']['name'] = 'Old product'
    latest = projection('456', stamp='2026-12-02T00:00:00+00:00')
    merged = _newer(old, latest)
    assert merged.get('rid') is None
    assert merged['productInfo'] == {'wbArticle': '456'}


def test_sparse_fetch_preserves_article_provenance_across_multiple_responses():
    old = projection('123', rid='purchase-123')
    sparse = projection(None, stamp='2026-12-02T00:00:00+00:00')
    retained = _newer(old, sparse)
    assert retained['rid'] == 'purchase-123'
    assert retained['rid_nm_id'] == '123'
    assert retained['rid_observed_at'] == old['observed_at']
    changed = _newer(retained, projection('456', stamp='2026-12-03T00:00:00+00:00'))
    assert changed.get('rid') is None


@pytest.mark.parametrize('child_article,expected', [('123', 1), ('456', 2)])
def test_explicit_pair_requires_consistent_fetch_article(child_article, expected):
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id='a', name='Synthetic', token_env='TEST'))
        db.add_all([
            ReviewSnapshot(account_id='a', feedback_id='first', nm_id=None,
                           raw_json=json.dumps({F12_KEY: projection('123')})),
            ReviewSnapshot(account_id='a', feedback_id='child', nm_id=None,
                           raw_json=json.dumps({F12_KEY: projection(child_article, parentFeedbackId='first')})),
        ])
        db.commit()
        assert len(list(review_units(db, ['a']))) == expected
    engine.dispose()
