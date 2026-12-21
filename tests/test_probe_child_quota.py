import asyncio
from types import SimpleNamespace
import pytest
from tools import probe_seller_order_position as probe
from app import services, communication_quota, wb_case_client


@pytest.mark.parametrize('paused,basic,requested',[(True,False,False),(False,True,False),(False,False,True)])
def test_probe_cannot_bypass_shared_pause_or_basic_quota(monkeypatch,paused,basic,requested):
    monkeypatch.setattr(services,'account_token',lambda *args:'test-token')
    engine=SimpleNamespace(dispose=lambda:None)
    monkeypatch.setattr(probe,'create_engine',lambda *args:engine)
    class Session:
        def __init__(self,*args):pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
    monkeypatch.setattr(probe,'Session',Session)
    monkeypatch.setattr(communication_quota,'list_wait',lambda *args:('pause',None) if paused else None)
    monkeypatch.setattr(wb_case_client,'basic_wb_token',lambda *args:basic)
    calls=[]
    class Client:
        def __init__(self,*args):pass
        async def __aenter__(self):return self
        async def __aexit__(self,*args):pass
        async def get_feedback(self,child,*,retry):
            assert retry is False
            calls.append(child)
            return {'error':False,'data':{'id':child,'parentFeedbackId':'parent'}}
    monkeypatch.setattr(wb_case_client,'WBCaseClient',Client)
    result=asyncio.run(probe.probe_child({'id':'parent','childFeedbackId':'child'},
        SimpleNamespace(wb_feedbacks_api_base_url='unused',wb_marketplace_api_base_url='unused')))
    assert result['requested']==requested
    assert len(calls)==int(requested)
