from datetime import date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, SalesReportOperation as Line
from app.sales_reconciliation import compare_report


def source(key=1, **values):
    return dict(reportId=77, rrdId=key, srid="purchase", nmId=100, quantity=1,
                docTypeName="Продажа", sellerOperName="Продажа", orderDt="2026-05-01",
                saleDt="2026-05-03", retailAmount=120.50, currency="RUB", **values)


@pytest.fixture
def db():
    engine=create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([Account(id=x,name=x,token_env='unused') for x in ('a','b')])
        db.flush()
        for account,report in [('a','77'),('b','77'),('a','88')]:
            db.add(Line(account_id=account,report_id=report,rrd_id='1',rid='purchase',nm_id='100',
                        operation='sale',order_date=date(2026,5,1),event_date=date(2026,5,3),amount='120.50',currency='RUB'))
        db.commit()
        yield db
    engine.dispose()


def test_complete_report_exact_scope_and_duplicate_source_row(db):
    result=compare_report(db,'a','77',[source(),source()],complete=True)
    assert result['matched'] and result['source_rows']==2 and result['stored_rows']==1
    assert result['source_totals']==result['stored_totals']
    assert result['source_totals']['amounts']==[{'operation':'sale','currency':'RUB','amount':'120.50'}]
    assert not compare_report(db,'a','77',[source()],complete=False)['matched']


def test_same_counts_cannot_hide_missing_and_extra_identity(db):
    result=compare_report(db,'a','77',[source(2)],complete=True)
    assert not result['matched'] and result['missing_rows']==result['extra_rows']==1


def test_exact_field_differences_are_reported(db):
    raw=source();raw['retailAmount']=125;raw['saleDt']='2026-05-04'
    result=compare_report(db,'a','77',[raw],complete=True)
    assert not result['matched'] and result['different_rows']==1
    assert result['different_fields']=={'amount':1,'event_date':1}
    assert result['source_totals']!=result['stored_totals']


def test_foreign_report_and_conflicting_rows_fail_closed(db):
    raw=source();raw['reportId']=88
    with pytest.raises(ValueError,match='scope'):compare_report(db,'a','77',[raw],complete=True)
    raw=source();raw['retailAmount']=1
    with pytest.raises(ValueError,match='conflicting'):compare_report(db,'a','77',[source(),raw],complete=True)


def test_excluded_accounting_rows_are_visible_not_counted_as_purchases(db):
    fee=source(2);fee.update(docTypeName='',sellerOperName='Логистика',quantity=0)
    result=compare_report(db,'a','77',[source(),fee],complete=True)
    assert result['matched'] and result['source_projected_rows']==1
    assert result['excluded_source_rows']=={'not_stored_by_sales_projection':1}
    assert result['unparsed_purchase_rows']==0


def test_unparsed_sale_must_be_investigated_even_if_stored_projection_matches(db):
    raw=source(2);raw['quantity']=2
    result=compare_report(db,'a','77',[source(),raw],complete=True)
    assert result['matched'] and result['unparsed_purchase_rows']==1


def test_report_without_saved_rows_is_checked_against_actual_source(db):
    fee=source();fee.update(reportId=99,docTypeName='',sellerOperName='Логистика',quantity=0)
    assert compare_report(db,'a','99',[fee],complete=True)['matched']
    sale=source();sale['reportId']=99
    result=compare_report(db,'a','99',[sale],complete=True)
    assert not result['matched'] and result['missing_rows']==1
