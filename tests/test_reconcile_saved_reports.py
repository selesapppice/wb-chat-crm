import json
from types import SimpleNamespace

import pytest

from tools import reconcile_saved_reports as batch
from tools.reconcile_sales_report import reconcile


@pytest.mark.parametrize('bad', ['../report', '', '1/2', '１２', '1'*21, 123])
def test_report_selector_rejects_non_numeric_paths(bad):
    assert reconcile(bad)['status'] == 'invalid_report_id'


def test_resume_skips_matches_stops_on_mismatch_and_keeps_evidence(tmp_path, monkeypatch):
    path = tmp_path/'result.json'
    path.write_text(json.dumps(dict(account_id=batch.ACCOUNT, report_ids=['1','2','3'],
        results={'1':dict(status='compared', matched=True, normalization_checked=True, unparsed_purchase_rows=0)})), encoding='utf-8')
    monkeypatch.setattr(batch, 'get_settings', lambda: SimpleNamespace(demo_mode=False))
    monkeypatch.setattr(batch, '_local', lambda _: True)
    monkeypatch.setattr(batch.time, 'sleep', lambda _: None)
    calls=[]
    def compare(report_id):
        calls.append(report_id)
        return dict(status='compared', matched=False, missing_rows=1)
    monkeypatch.setattr(batch, 'reconcile', compare)
    assert batch.run(path, resume=True) == 2
    assert calls == ['2']
    saved=json.loads(path.read_text(encoding='utf-8'))
    assert saved['results']['2']['missing_rows'] == 1
    assert '3' not in saved['results'] and 'completed_at' not in saved
    monkeypatch.setattr(batch, 'reconcile', lambda _: dict(status='compared', matched=True,
                                                        normalization_checked=True, unparsed_purchase_rows=0))
    assert batch.run(path, resume=True) == 0
    saved=json.loads(path.read_text(encoding='utf-8'))
    assert len(saved['results']) == 3 and saved['completed_at']


def test_rate_limit_reservation_wait_is_retried_but_provider_backoff_stops(tmp_path, monkeypatch):
    path=tmp_path/'result.json'
    path.write_text(json.dumps(dict(account_id=batch.ACCOUNT,report_ids=['1'],results={})),encoding='utf-8')
    monkeypatch.setattr(batch,'get_settings',lambda:SimpleNamespace(demo_mode=False))
    monkeypatch.setattr(batch,'_local',lambda _:True)
    waits=[]
    monkeypatch.setattr(batch.time,'sleep',waits.append)
    outcomes=iter([dict(status='shared_rate_limit_wait'),dict(status='wb_rate_limited',retry_at='later')])
    monkeypatch.setattr(batch,'reconcile',lambda _:next(outcomes))
    assert batch.run(path,resume=True)==2
    assert waits==[batch.INTERVAL]
    assert json.loads(path.read_text(encoding='utf-8'))['results']['1']['retry_at']=='later'


def test_unparsed_sale_is_not_accepted_as_full_reconciliation():
    assert not batch.accepted(dict(matched=True))
    assert not batch.accepted(dict(matched=True, normalization_checked=True, unparsed_purchase_rows=1))
