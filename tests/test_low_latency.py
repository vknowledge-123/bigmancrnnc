"""Local only. Recorded-format packets, simulated account and temporary journals."""
import json
import struct
import threading
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.dhan import BrokerError, MarketRateLimit
from app.latency import Monitor
from app.models import Bar
from app.nifty_bias import first_entry
from app.nifty_buy_minutes import BuyMinutes
from app.price_action import MissingPatternData
from app.realtime import Stream, INDEX, EquityView, candles, quotes
from app.stock_broker import StockBroker
from app.stock_execution import StockExecutor
from app.store import Store
from test_nifty_buy import env, history, settings, START

OPEN=START.replace(hour=9,minute=15,second=0,microsecond=0)
MIN=timedelta(minutes=1)
OPTION=(2,'900')


def tick(key,stamp,price):
    segment,sid=key
    if not segment:
        return struct.pack('<BHBIfI',2,16,segment,int(sid),price,int(stamp.timestamp()))
    packet=bytearray(162)
    struct.pack_into('<BHBIfHI',packet,0,8,162,segment,int(sid),price,1,int(stamp.timestamp()))
    struct.pack_into('<IIHHff',packet,62,100,200,2,3,price-.05,price+.05)
    return bytes(packet)


def feed(at):
    b=SimpleNamespace(quotes=Mock(return_value={'fallback':True}))
    b.stream=st=Stream(b,SimpleNamespace(monitor=Monitor()),threading.Event(),lambda:at[0])
    st.active={INDEX,OPTION,(1,'80')}
    st.since=dict.fromkeys(st.active,OPEN)
    st.connected=True
    return st


def test_complete_bars_depth_aggregation_and_stale_fallback():
    at=[OPEN]
    st=feed(at)
    view=EquityView(st,['80'])
    for n in range(3):
        at[0]=OPEN+n*MIN
        st.receive(tick(INDEX,at[0],25000+n)+tick(OPTION,at[0],120))
        assert len(st.history(INDEX,at[0]))==n
        at[0]+=timedelta(seconds=59)
        st.receive(tick(INDEX,at[0],25005+n)+tick(OPTION,at[0],130)+tick((1,'80'),at[0],60))
    at[0]+=timedelta(seconds=1)
    spot,option,issue=BuyMinutes(st.broker,{'security_id':'900'},st.day).poll(at[0])
    assert len(spot)==len(option)==3 and not issue
    assert st.threes[INDEX][OPEN].close==25007
    assert st.threes[OPTION][OPEN].low==120
    assert view.snapshot(at[0])[1]['80',OPEN].close==60
    assert st.wake.is_set() and st.monitor.snapshot()['stats']['candle']['count']==3
    assert quotes(st.broker,['900'])['900']['ask']==130.05
    assert not st.broker.quotes.called
    st.connected=False
    assert quotes(st.broker,['900'])=={'fallback':True}
    st.connected=True
    at[0]+=timedelta(seconds=10)
    assert quotes(st.broker,['900'])=={'fallback':True}
    assert st.broker.quotes.call_count==2


def test_partial_subscription_and_stall_require_exact_repair():
    at=[OPEN+timedelta(seconds=58)]
    st=feed(at)
    st.since[INDEX]=OPEN+MIN
    st.receive(tick(INDEX,at[0],24000))
    at[0]=OPEN+MIN
    st.receive(tick(INDEX,at[0],24001))
    at[0]+=MIN
    assert not st.history(INDEX,at[0],False)
    rows=[Bar(timestamp=OPEN+i*MIN,open=1,high=2,low=1,close=2) for i in range(3)]
    st.broker.spot_history=Mock(return_value=rows[:2])
    assert candles(st.broker,st.day,at[0])==rows[:2]
    assert candles(st.broker,st.day,at[0])==rows[:2]
    st.broker.spot_history.assert_called_once()
    with pytest.raises(ValueError):st.seed(INDEX,[rows[0],rows[0]],at[0])
    st.seed(INDEX,rows,at[0])
    assert len(st.minutes[INDEX])==2
    with pytest.raises(ValueError):st.receive(b'bad')


def test_universe_and_nearby_preload(monkeypatch):
    st=feed([OPEN])
    st.broker.master=lambda:[dict(strike=k,expiry=str(st.day),option_type=c,security_id=str(k)+c)
                             for k in range(24500,25900,50) for c in ('CE','PE')]
    st.broker.sector_index_master=lambda:{str(i):dict(security_id=str(i)) for i in range(14,23)}
    st.broker.equity_master=lambda:[]
    monkeypatch.setattr('app.realtime.reference',lambda *a:{'security_id':'4000'})
    monkeypatch.setattr('app.realtime.resolve_nifty50',lambda *_:dict(rows=[
        dict(status='included',security_id=str(i)) for i in range(50)]))
    monkeypatch.setattr('app.realtime.option_master',lambda *_:[])
    st.prepare()
    assert len(st.wanted)==61 and (2,'4000') in st.wanted
    assert sorted(r['strike'] for r in st.nearby(25194))==sorted(list(range(24900,25500,100))*2)


@pytest.mark.parametrize('side',['bullish','bearish'])
def test_stream_paper_entry_waits_until_plus_one_and_never_submits(tmp_path,side):
    ex,r,b,at=env(tmp_path,direction=side)
    st=b.stream=feed(at)
    st.index_options=[b.master()[1]]
    st.receive(tick(INDEX,at[0],25000)+tick(OPTION,at[0],150))
    b.quotes=Mock(side_effect=AssertionError('unexpected REST quote'))
    b.master=Mock(side_effect=AssertionError('unexpected cold lookup'))
    ex.step(r)
    assert r['current'] is None
    at[0]+=timedelta(seconds=1)
    ex.step(r)
    assert r['current']['entry_time']==at[0].isoformat()
    assert r['current']['entry']==150.05
    assert not b.sent
    metrics=ex.store.monitor.snapshot()['stats']
    assert metrics['submit']['last']==0 and 'paper_fill' in metrics and 'ack' not in metrics
    ex.shutdown()


def test_cached_scan_rebuilds_after_correction_and_does_not_retain_future():
    data=history()
    s=settings().nifty.model_copy(update={'bias_rule_version':2,'entry_confirmation':'price_action'})
    bars=[data.spot[0].model_copy(update={'timestamp':OPEN+n*MIN}) for n in range(15)]
    def scan(rows,n,cache=None):
        return first_entry(rows,data.daily,OPEN.date(),s,asof=OPEN+n*MIN,scan_cache=cache,
                           bias_info={'bias':'bullish'})
    cache={}
    assert scan(bars,8,cache)==scan(bars[:8],8)
    bars[0].low-=25
    assert scan(bars[:9],9,cache)==scan(bars[:9],9)
    scan(bars,10,cache)
    with pytest.raises(MissingPatternData):scan(bars[:10],11,cache)
    assert scan(bars,12,cache)==scan(bars,12)


def test_account_snapshot_one_use_pending_gate_and_pacing(tmp_path):
    calls=[]
    pending=[]
    def respond(req):
        path=req.url.path.split('/')[-1]
        calls.append(path)
        if path=='margincalculator':
            assert json.loads(req.content)['quantity']==65
            return httpx.Response(200,json={'totalMargin':500})
        if path=='fundlimit':return httpx.Response(200,json={'availableBalance':600})
        return httpx.Response(200,json=pending if path=='orders' else [])
    b=StockBroker(dict(client_id='test',access_token='test'),tmp_path,httpx.MockTransport(respond))
    b.market_pacing.spacing=dict(b.market_pacing.spacing,account=.005)
    ex=StockExecutor(Store(tmp_path),lambda:b)
    r=dict(id='test',mode='live')
    args=(b,r,START,'900',1,65,120,'NSE_FNO','Nifty option')
    ex.prepare(b,r,START)
    ex.checks(*args)
    assert len(calls)==4 and ex.prepared is None
    pending.append(dict(securityId='900',exchangeSegment='NSE_FNO',orderStatus='PENDING'))
    with pytest.raises(BrokerError,match='pending'):ex.checks(*args)
    assert calls.count('orders')==2 and calls.count('margincalculator')==1
    with pytest.raises(ValueError):b.call('POST','/orders',{},'account')
    ex.shutdown()
    b.http.close()


def test_option_exit_rechecks_ownership_even_between_reconciliations(tmp_path):
    ex,r,b,at=env(tmp_path,'live')
    st=b.stream=feed(at)
    st.index_options=[b.master()[1]]
    st.receive(tick(INDEX,at[0],25000)+tick(OPTION,at[0],150))
    ex.step(r)
    assert not b.sent
    at[0]+=timedelta(seconds=1)
    ex.step(r)
    assert len(b.sent)==1
    b.net=10
    b.book[0]['orderStatus']='TRADED'
    b.tradebook=[dict(orderId='1',exchangeTradeId='a',securityId='900',exchangeSegment='NSE_FNO',
        productType='INTRADAY',transactionType='BUY',tradedQuantity=10,tradedPrice=150)]
    ex.step(r)
    assert r['status']=='open'
    # Exposure changed externally. A premium stop must reconcile before selling.
    b.net=0
    st.receive(tick(OPTION,at[0],95))
    with pytest.raises(BrokerError,match='position differs'):ex.step(r)
    assert len(b.sent)==1 and r['current']['exit_reason']=='stop'
    ex.shutdown()


def test_fresh_premium_still_available_for_exit_on_spot_outage():
    at=[OPEN]
    st=feed(at)
    st.receive(tick(OPTION,at[0],100))
    st.broker.quotes.side_effect=MarketRateLimit('quote',3)
    with pytest.raises(MarketRateLimit):quotes(st.broker,['900'])
    assert quotes(st.broker,['900'],exits=True)['900']['ltp']==100


def test_no_preflight_retry_on_throttle(tmp_path):
    handler=Mock(return_value=httpx.Response(429,headers={'Retry-After':'20'}))
    b=StockBroker(dict(client_id='test',access_token='test'),tmp_path,httpx.MockTransport(handler))
    for path in ('/fundlimit','/orders'):
        with pytest.raises(MarketRateLimit):b.call('GET',path,group='account')
    assert handler.call_count==1
    b.http.close()


def test_push_origin_auth_and_committed_changes(tmp_path):
    from app.main import create_app
    app=create_app(tmp_path,start_worker=False)
    store=app.state.store
    origin={'origin':'http://testserver'}
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect),client.websocket_connect('/api/updates',headers=origin):pass
        assert client.post('/api/login',headers={'X-Condor-Request':'1'},
            json={'password':(tmp_path/'admin-password.txt').read_text()}).is_success
        with pytest.raises(WebSocketDisconnect),client.websocket_connect('/api/updates',headers={'origin':'http://example.com'}):pass
        with client.websocket_connect('/api/updates',headers=origin) as ws:
            assert ws.receive_json()['changes']==['ready']
            store.put('job','test',dict(status='running',secret='private'))
            result=ws.receive_json()
            assert 'job' in result['changes'] and 'private' not in str(result)
            store.summaries('job',['status'])[0]['status']='modified'
            assert store.summaries('job',['status'])[0]['status']=='running'
            store.put('job','test',dict(status='done'))
            assert store.summaries('job',['status'])[0]['status']=='done'


def test_backtest_process_runs_signals_separately(tmp_path):
    import os
    from app.jobs import Jobs,replay_cpu
    store=Store(tmp_path)
    store.acquire()
    jobs=Jobs(store)
    data=history()
    s=settings().nifty
    rows=[data.spot[0].model_copy(update={'timestamp':OPEN+i*MIN}) for i in range(15)]
    def work(progress,cancel):
        args=(rows,data.daily,OPEN.date(),s)
        kw=dict(asof=OPEN+12*MIN,bias_info={'bias':'bullish'})
        result=replay_cpu(first_entry,*args,**kw)
        return dict(pid=replay_cpu(os.getpid),equal=result==first_entry(*args,**kw))
    try:
        job=jobs.start('nifty_buy_backtest',work)
        jobs.active[job['id']][1].join(timeout=30)
        record=store.get('job',job['id'])
        assert record['status']=='complete',record
        assert record['result']['equal'] and record['result']['pid']!=os.getpid()
    finally:
        jobs.shutdown()
        store.release()
