from datetime import date, datetime
from io import BytesIO
import json
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main, overview_export
from app.database import Base
from app.models import Account, Chat, ManagerReport, ManagerReportRevision, ReviewSnapshot
from app.workspace_modules import get_workspace_db
from app.xlsx_export import NS

URL = '/api/workspace/analytics/overview.xlsx'


@pytest.fixture
def local(tmp_path, monkeypatch, two_synthetic_accounts):
    engine = create_engine(f"sqlite:///{tmp_path / 'overview.db'}", connect_args={'check_same_thread': False})
    with engine.connect() as c:
        c.exec_driver_sql('PRAGMA journal_mode=WAL')
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        for account in ('zhelezoglo', 'darashina'):
            db.add(Account(id=account, name=account, token_env='TEST'))
        db.add_all([
            ReviewSnapshot(account_id='zhelezoglo', feedback_id='original', nm_id='123', rating=1,
                           review_created_at=datetime(2026, 11, 1), raw_json='{}'),
            ReviewSnapshot(account_id='zhelezoglo', feedback_id='supplement', nm_id='123', rating=5,
                           review_created_at=datetime(2026, 12, 8), current_text='PRIVATE text',
                           raw_json=json.dumps({'parentFeedbackId': 'original', 'token': 'PRIVATE secret'})),
            ReviewSnapshot(account_id='darashina', feedback_id='other', nm_id='456', rating=2,
                           review_created_at=datetime(2026, 12, 8), raw_json='{}'),
        ])
    def test_db():
        with sessions() as db:
            yield db
    monkeypatch.setattr(main, 'auth_session_factory', sessions)
    monkeypatch.setattr(main.app, 'dependency_overrides', {**main.app.dependency_overrides,
                         main.get_db: test_db, get_workspace_db: test_db})
    client = TestClient(main.app, base_url='http://127.0.0.1:8812')
    yield client, sessions
    client.close()
    engine.dispose()


def rows(book, number):
    root = ET.fromstring(book.read(f'xl/worksheets/sheet{number}.xml'))
    assert root.find(f'.//{{{NS}}}f') is None
    width = len(root.find(f'.//{{{NS}}}row[@r="4"]'))
    result = []
    for row in root.iter(f'{{{NS}}}row'):
        if int(row.get('r')) < 5:
            continue
        values = {c.get('r')[0]: ''.join(c.itertext()) for c in row}
        result.append([values.get(chr(65 + i), '') for i in range(width)])
    return result


def test_export_matches_supplement_date_and_original_cohort(local, sign_in_pilot):
    client, sessions = local
    sign_in_pilot(client, sessions, 'manager')
    response = client.get(URL, params={'account_id': 'zhelezoglo', 'period': 'day',
                                     'anchor': '2026-12-08', 'metric': 'review_supplements'})
    assert response.status_code == 200 and 'no-store' in response.headers['cache-control']
    with ZipFile(BytesIO(response.content)) as book:
        summary = dict(rows(book, 1))
        assert summary['Поступило отзывов'] == '0'
        assert summary['Дополнений'] == '1'
        detail = rows(book, 3)
        assert len(detail) == 1 and detail[0][:2] == ['zhelezoglo', 'supplement']
        assert 'PRIVATE' not in ''.join(book.read(name).decode() for name in book.namelist())
    response = client.get(URL, params={'account_id': 'zhelezoglo', 'period': 'month', 'anchor': '2026-11-01'})
    with ZipFile(BytesIO(response.content)) as book:
        summary = dict(rows(book, 1))
        assert summary['Поступило отзывов'] == '1' and summary['Средняя оценка'] == '5.0'
        assert rows(book, 3)[0][1] == 'original'


def test_export_is_one_snapshot_during_concurrent_import(local, sign_in_pilot, monkeypatch):
    client, sessions = local
    sign_in_pilot(client, sessions, 'manager')
    original = overview_export.analytics.overview
    def during_import(*args):
        result = original(*args)
        with sessions.begin() as db:
            db.add(ReviewSnapshot(account_id='zhelezoglo', feedback_id='new', nm_id='123', rating=4,
                                  review_created_at=datetime(2026, 11, 2), raw_json='{}'))
        return result
    monkeypatch.setattr(overview_export.analytics, 'overview', during_import)
    response = client.get(URL, params={'account_id': 'zhelezoglo'})
    assert response.status_code == 200
    with ZipFile(BytesIO(response.content)) as book:
        assert dict(rows(book, 1))['Поступило отзывов'] == '1'
        assert len(rows(book, 3)) == 1


def test_export_rejects_employee_scope_invalid_metric_and_truncated_data(local, sign_in_pilot, monkeypatch):
    client, sessions = local
    sign_in_pilot(client, sessions, 'employee')
    assert client.get(URL).status_code == 403
    sign_in_pilot(client, sessions, 'manager')
    assert client.get(URL, params={'account_id': 'unknown'}).status_code == 404
    assert client.get(URL, params={'metric': 'unknown'}).status_code == 422
    monkeypatch.setattr(overview_export, 'MAX_ROWS', 1)
    assert client.get(URL).status_code == 413


def test_negative_export_includes_all_pages_of_old_reviews_resolved_today(local, sign_in_pilot):
    client, sessions = local
    sign_in_pilot(client, sessions, 'manager')
    account = 'zhelezoglo'
    with sessions.begin() as db:
        for i in range(1, 24):
            db.add(Chat(id=i, account_id=account, wb_chat_id=str(i)))
            db.add(ReviewSnapshot(account_id=account, feedback_id=f'old-{i}', rating=1, nm_id='123',
                                  review_created_at=datetime(2026, 11, 1)))
            db.add(ManagerReport(id=i, account_id=account, chat_id=i, report_date=date(2026, 11, 1),
                                 status='complete', negative_result='deleted', review_feedback_id=f'old-{i}'))
            db.add(ManagerReportRevision(account_id=account, report_id=i, event='report_edited',
                created_at=datetime(2026, 12, 8, 8), changes_json=json.dumps({k: {'after': v} for k, v in
                    dict(status='complete', negative_result='deleted', review_feedback_id=f'old-{i}').items()})))
    params = {'account_id': account, 'period': 'day', 'anchor': '2026-12-08', 'group': 'covered'}
    response = client.get('/api/workspace/analytics/negative.xlsx', params=params)
    assert response.status_code == 200
    from app.reporting import report_summary
    with sessions() as db:
        screen = report_summary(db, account, date(2026, 12, 8), date(2026, 12, 8))
    with ZipFile(BytesIO(response.content)) as book:
        summary = dict(rows(book, 1))
        assert summary['Подтверждено результатов за период'] == str(screen['negative_summary']['covered']) == '23'
        assert summary['Поступило за период'] == '0'
        assert len(rows(book, 3)) == 23
        assert {r[1] for r in rows(book, 3)} == {f'old-{i}' for i in range(1, 24)}
        assert len({r[3] for r in rows(book, 3)}) == 1
    sign_in_pilot(client, sessions, 'employee')
    assert client.get('/api/workspace/analytics/negative.xlsx', params=params).status_code == 403
