import json
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from app.dhan import Dhan, bars, BrokerError, limit_price, unwrap
from app.main import create_app
from app.models import HistoryRequest, IST
from app.history import download_history


@pytest.fixture
def client(tmp_path):
    app=create_app(tmp_path,start_worker=False)
    with TestClient(app) as c:
        password=(tmp_path/'admin-password.txt').read_text()
        assert c.post('/api/login',json={'password':password},headers={'X-Condor-Request':'1'}).status_code==200
        c.headers['X-Condor-Request']='1'
        yield c,app


def test_auth_required_and_logout(client):
    c,app=client
    assert c.get('/api/state').status_code==200
    assert c.post('/api/logout',json={}).status_code==200
    assert c.get('/api/state').status_code==401


def test_csrf_and_remote_host_blocked(client):
    c,_=client
    assert c.post('/api/settings',json={},headers={'Origin':'https://evil.example'}).status_code==403
    assert c.get('/api/state',headers={'Host':'evil.example'}).status_code==403
    assert c.post('/api/settings',json={},headers={'X-Condor-Request':''}).status_code==403


def test_credentials_encrypted_and_never_returned(client):
    c,app=client
    token='test-private-token-1234567890'
    assert c.post('/api/credentials',json={'client_id':'123','access_token':token}).status_code==200
    assert token not in c.get('/api/state').text
    assert token not in json.dumps(app.state.store.get('private','dhan'))
    assert app.state.store.credentials()['access_token']==token


def test_validation_never_echoes_secrets(client):
    c,_=client
    result=c.post('/api/credentials',json={'client_id':'not numeric','access_token':'private-token-short'})
    assert result.status_code==422
    assert 'private-token-short' not in result.text


def test_static_and_openapi(client):
    c,_=client
    assert 'Nifty Condor' in c.get('/').text
    assert c.get('/static/app.js').status_code==200
    schema=c.get('/api/openapi.json').json()
    assert '/api/backtests' in schema['paths']


def test_dhan_rest_submit_shape_and_empty_cancel(tmp_path):
    seen=[]
    def handler(request):
        seen.append(request)
        if request.method=='DELETE': return httpx.Response(202,content=b'')
        return httpx.Response(200,json={'orderId':'one','orderStatus':'PENDING'})
    b=Dhan({'client_id':'123','access_token':'private'},tmp_path,transport=httpx.MockTransport(handler))
    b.submit(dict(correlation='ic-test',delta=-50,security_id='555',price=12.5))
    payload=json.loads(seen[0].content)
    assert payload['exchangeSegment']=='NSE_FNO' and payload['productType']=='INTRADAY'
    assert payload['orderType']=='LIMIT' and payload['quantity']==50 and payload['transactionType']=='SELL'
    assert payload['correlationId']=='ic-test' and payload['dhanClientId']=='123'
    assert b.cancel('one') is None


def test_dhan_nested_envelope_and_array_validation():
    assert unwrap({'status':'success','data':{'data':{'value':3}}})=={'value':3}
    with pytest.raises(BrokerError): unwrap({'status':'failure','data':{}})
    with pytest.raises(BrokerError): bars({'timestamp':[1],'open':[]})


def test_fixed_option_history_uses_exact_security_id(tmp_path):
    from datetime import date
    seen=[]
    def handler(request):
        seen.append(request)
        return httpx.Response(200,json={'timestamp':[1795751700],'open':[10],'high':[11],'low':[9],'close':[10]})
    b=Dhan({'client_id':'123','access_token':'private'},tmp_path,transport=httpx.MockTransport(handler))
    try:
        result=b.option_history(date(2026,11,27),{'security_id':'47920'})
    finally:
        b.http.close()
    body=json.loads(seen[0].content)
    assert seen[0].url.path=='/v2/charts/intraday'
    assert body['securityId']=='47920' and body['instrument']=='OPTIDX'
    assert body['exchangeSegment']=='NSE_FNO' and body['interval']=='1'
    assert body['fromDate']=='2026-11-27 09:15:00' and body['toDate']=='2026-11-27 15:30:00'
    assert len(result)==1


def test_limit_tick_rounding():
    q={'bid':10.13,'ask':10.17}
    assert limit_price(q,50,.05,2)==10.30
    assert limit_price(q,-50,.05,2)==10


def test_rolling_actual_strikes_are_preserved():
    stamp=datetime(2026,10,26,9,25,tzinfo=IST)
    from app.models import Bar
    bar=Bar(timestamp=stamp,open=10,high=11,low=9,close=10)
    class Fake:
        def daily(self,*a): return [bar.model_copy(update={'timestamp':stamp.replace(day=23)})]
        def spot_history(self,*a): return [bar]
        def rolling(self,req,offset,kind):
            return {kind.lower():dict(timestamp=[int(stamp.timestamp())],open=[10],high=[11],low=[9],close=[10],volume=[100],strike=[25000+50*offset])}
    req=HistoryRequest(session_date='2026-10-26',expiry_date='2026-10-29',historical_lot_size=50,mapping_confirmed=True,strike_range=1)
    data=download_history(Fake(),req,lambda *a:None,lambda:False)
    assert {b.strike for b in data.options}=={24950,25000,25050}
    assert {b.expiry.isoformat() for b in data.options}=={'2026-10-29'}
    assert data.metadata['expiry_mapping'].startswith('USER_CONFIRMED')


def test_spot_history_includes_opening_minute_with_exclusive_start_boundary(tmp_path):
    from datetime import date
    def handler(request):
        body=json.loads(request.content)
        assert body['interval']=='1' and body['securityId']=='13' and body['exchangeSegment']=='IDX_I'
        start=datetime.fromisoformat(body['fromDate']).replace(tzinfo=IST)
        stamps=[datetime(2026,10,26,9,m,tzinfo=IST) for m in (14,15,16,17)]
        selected=[s for s in stamps if s>start]
        return httpx.Response(200,json={'timestamp':[s.timestamp() for s in selected],
            'open':[25000]*len(selected),'high':[25010]*len(selected),
            'low':[24990]*len(selected),'close':[25000]*len(selected)})
    b=Dhan({'client_id':'123','access_token':'fake'},tmp_path,transport=httpx.MockTransport(handler))
    try:
        rows=b.spot_history(date(2026,10,26))
        assert [r.timestamp.minute for r in rows]==[15,16,17]
    finally:b.http.close()
