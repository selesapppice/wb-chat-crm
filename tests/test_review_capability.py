import json
from datetime import timedelta
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.database import Base
from app.models import Account,InternalWbObservation,utcnow
from app.review_capability import saved_capability,PATH,HOST,SOURCE
from app.adspower_capture import _source_key

@pytest.mark.parametrize('account,rid,fid,flag,error,confirmed',[
 ('a','rid','f',False,False,True),('a','rid','f',True,False,True),
 ('b','rid','f',False,False,False),('a','other','f',False,False,False),
 ('a','rid','other',False,False,False),('a','rid','f','false',False,False),
 ('a','rid','f',False,True,False)])
def test_exact_observed_eligibility_never_enables_send(account,rid,fid,flag,error,confirmed):
 engine=create_engine('sqlite://');Base.metadata.create_all(engine)
 with Session(engine) as db:
  db.add(Account(id='a',name='A',token_env='unused'));db.flush()
  db.add(InternalWbObservation(account_id='a',supplier_id='sid',event_id='e',event_hash='h',
   source_key=SOURCE,host=HOST,path=PATH+'rid',method='GET',response_json=json.dumps({
    'error':error,'data':{'canRequestChildFeedback':flag,'hasChildFeedback':True,
     'feedback':{'id':'f','feedbackInfo':{'rid':'rid'}}}})))
  db.commit()
  result=saved_capability(db,account,rid,fid)
  assert result['confirmed']==confirmed and result['action_enabled'] is False
  if confirmed: assert result['allowed_when_observed'] is flag
  row=db.query(InternalWbObservation).one()
  db.add(InternalWbObservation(account_id='a',supplier_id='sid',event_id='e2',event_hash='h2',
   source_key=SOURCE,host=HOST,path=PATH+'rid',method='GET',observed_at=utcnow()+timedelta(seconds=1),
   response_json='{"error":true}'))
  db.commit()
  assert not saved_capability(db,'a','rid','f')['confirmed']
 engine.dispose()

def test_capture_is_read_only_exact_host():
 assert _source_key(HOST,PATH+'rid','GET',{},None,set())==SOURCE
 assert _source_key('other.example',PATH+'rid','GET',{},None,set())!=SOURCE
 assert _source_key(HOST,PATH+'rid','POST',{},None,set())!=SOURCE


def test_bridge_repeated_earlier_payload_becomes_latest_observation_without_duplicate(monkeypatch):
 from app.internal_bridge import ingest,pair
 from sqlalchemy import select,func
 from datetime import datetime,timezone
 engine=create_engine('sqlite://');Base.metadata.create_all(engine)
 now=datetime(2026,12,9,10,tzinfo=timezone.utc)
 monkeypatch.setattr('app.internal_bridge.utcnow',lambda:now+timedelta(hours=1))
 with Session(engine) as db:
  db.add(Account(id='a',name='A',token_env='unused'));db.commit();pair(db,'a','sid')
  for n,allowed in enumerate((True,False,True)):
   stamp=now+timedelta(minutes=n)
   payload={'account_id':'a','supplier_id':'sid','source_key':SOURCE,'observed_at':stamp.isoformat(),
    'request':{'host':HOST,'path':PATH+'rid','method':'GET'},
    'response':{'error':False,'data':{'canRequestChildFeedback':allowed,
      'feedback':{'id':'f','feedbackInfo':{'rid':'rid'}}},'authorizev3':'private'}}
   ingest(db,payload,allowed_hosts={HOST},max_bytes=100000)
   assert saved_capability(db,'a','rid','f')['allowed_when_observed'] is allowed
  assert db.scalar(select(func.count()).select_from(InternalWbObservation))==2
  assert all('private' not in row.response_json for row in db.scalars(select(InternalWbObservation)))
 engine.dispose()


@pytest.mark.parametrize('value,expected',[
 (1772000000000,'2026-02-25T06:13:20Z'),('2026-02-25T09:13:20+03:00','2026-02-25T06:13:20Z'),
 ('0001-01-01T00:00:00Z',None),(None,None),(True,None),(4102444800000,None),('junk',None)])
def test_purchase_date_requires_exact_rid_and_plausible_value(value,expected):
 from app.review_capability import saved_purchase_date
 engine=create_engine('sqlite://');Base.metadata.create_all(engine)
 with Session(engine) as db:
  db.add(Account(id='a',name='A',token_env='unused'));db.flush()
  db.add(InternalWbObservation(account_id='a',supplier_id='sid',event_id='e',event_hash='h',
   source_key=SOURCE,host=HOST,path=PATH+'rid',method='GET',response_json=json.dumps({
    'error':False,'data':{'feedback':{'id':'f','feedbackInfo':{'rid':'rid','purchaseDate':value}}}})))
  db.commit()
  assert saved_purchase_date(db,'a','rid')==expected
  assert saved_purchase_date(db,'a','other') is None
  assert saved_purchase_date(db,'b','rid') is None
  assert saved_purchase_date(db,'a','') is None
 engine.dispose()
