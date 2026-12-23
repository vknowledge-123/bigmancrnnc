from datetime import datetime,timedelta,date
from copy import deepcopy
import struct
import json
import pytest
import httpx
from fastapi.testclient import TestClient
from app.models import Bar,IST
from app.stock_models import StockSettings,StockStartRequest
from app.stock_strategy import ranking,stock_confirmation,risk_plan,next_full_candle
from app.stock_data import parse_universe,StockData,members
from app.stock_backtest import replay_day,simulate_trade
from app.stock_execution import StockExecutor
from app.stock_broker import StockBroker
from app.stock_market import EquityFeed
from app.store import Store
from app.price_action import entry_signal,MissingPatternData
from test_price_action import pattern,previous,opening_history,START


def context(bear=False):
    nifty=opening_history(bear)+pattern(bear)
    if bear:nifty[13].high=25004
    else:nifty[13].low=24996
    nifty += [Bar(timestamp=START+timedelta(minutes=i),open=25000,high=25001,low=24999,close=25000) for i in range(5,16)]
    stocks={};priors={};members_=[]
    for symbol,sid,base in [('AAA','100',102),('BBB','200',101)]:
        rows=[]
        for minute in range(15,41):
            op,hi,lo,cl=base,base+.2,base-.2,base
            if symbol=='AAA' and minute==27:op,hi,lo,cl=101.4,101.5,100.4,100.5
            if symbol=='AAA' and minute==28:op,hi,lo,cl=100.5,101.3,100.4,101
            if symbol=='AAA' and minute==29:op,hi,lo,cl=101,102.2,100.5,102
            if bear:op,hi,lo,cl=200-op,200-lo,200-hi,200-cl
            rows.append(Bar(timestamp=START.replace(minute=minute),open=op,high=hi,low=lo,close=cl))
        stocks[symbol]=rows;priors[symbol]=Bar(timestamp=previous().timestamp,open=100,high=101,low=99,close=100)
        members_.append(dict(symbol=symbol,security_id=sid,tick_size=.05,status='included',isin='ISIN'+sid,series='EQ'))
    return dict(nifty=nifty,previous_nifty=previous(bear),stocks=stocks,previous=priors,members=members_)


def settings():
    s=StockSettings(risk_mode='candle',cost_sl_enabled=False);s.nifty.entry_time='09:25';s.nifty.exit_time='09:40';return s


@pytest.mark.parametrize('bear',[False,True])
def test_running_extreme_replaces_anchor_retest(bear):
    c=context(bear);s=settings();at=START+timedelta(minutes=5)
    signal,a=entry_signal(c['nifty'],c['previous_nifty'],START.date(),s.nifty,at)
    assert signal==at and a['retest_rule']=='updated_day_extreme_sweep'
    assert a['retest_level']==(25003 if bear else 24997)
    c['nifty'][13].high=25003 if bear else c['nifty'][13].high
    c['nifty'][13].low=24997 if not bear else c['nifty'][13].low
    assert entry_signal(c['nifty'],c['previous_nifty'],START.date(),s.nifty,at)[0] is None


def test_gap_exemption_keeps_anchor_retest_version_two():
    c=context();c['nifty']=opening_history()+pattern();c['nifty'][0]=c['nifty'][0].model_copy(update=dict(open=25300,high=25301,low=24998,close=25000))
    signal,a=entry_signal(c['nifty'],c['previous_nifty'],START.date(),settings().nifty,START+timedelta(minutes=5))
    assert signal and a['retest_rule']=='anchor_retest' and not a['sweep_required']


def test_running_extreme_requires_pre_scan_minutes():
    c=context();c['nifty'].pop(6)
    with pytest.raises(MissingPatternData):entry_signal(c['nifty'],c['previous_nifty'],START.date(),settings().nifty,START+timedelta(minutes=5))


@pytest.mark.parametrize('bear',[False,True])
def test_ranking_confirmation_replay_mirrors(bear):
    c=context(bear);s=settings();known=START+timedelta(minutes=5)
    leader,ranks=ranking(c,known,'bearish' if bear else 'bullish')
    assert leader['symbol']=='AAA' and abs(leader['change_pct'])==pytest.approx(2)
    signal,a=stock_confirmation(c['stocks']['AAA'],START.date(),'bearish' if bear else 'bullish',known,known+timedelta(minutes=15))
    assert signal==known and a['entry_not_before'][11:19]=='09:30:01'
    day=replay_day(c,START.date(),s)
    assert day['status']=='complete' and len(day['trades'])==1
    t=day['trades'][0];assert t['symbol']=='AAA' and t['entry_time'][11:19]=='09:30:01'
    assert t['planned_risk']<=1000 and t['position_value']<=100000


def test_frozen_leader_not_replaced_and_old_confirmation_not_reused():
    c=context();known=START+timedelta(minutes=5)
    leader,_=ranking(c,known,'bullish')
    for b in c['stocks']['BBB']:
        if b.timestamp>=known:b.open=110;b.high=111;b.low=109;b.close=110
    assert leader['symbol']=='AAA'
    signal,_=stock_confirmation(c['stocks']['AAA'],START.date(),'bullish',known+timedelta(minutes=1),known+timedelta(minutes=5))
    assert signal is None
    assert replay_day(c,START.date(),settings())['trades'][0]['symbol']=='AAA'


def test_missing_competitor_fails_ranking_and_ties_are_deterministic():
    c=context();known=START+timedelta(minutes=5)
    c['stocks']['BBB'][14].close=102;c['stocks']['BBB'][14].high=102
    assert ranking(c,known,'bullish')[0]['symbol']=='AAA'
    c['stocks']['BBB'].pop(14)
    with pytest.raises(MissingPatternData):ranking(c,known,'bullish')


def test_risk_and_ambiguous_stop_before_target_and_gap():
    c=context();s=settings();known=START+timedelta(minutes=5);leader,_=ranking(c,known,'bullish')
    _,a=stock_confirmation(c['stocks']['AAA'],START.date(),'bullish',known,known)
    entrybar=next(b for b in c['stocks']['AAA'] if b.timestamp==known)
    entrybar.high=110;entrybar.low=99
    t=simulate_trade(c,leader,a,known,'bullish',s)
    assert t['reason']=='stop'
    entrybar.low=101.8;entrybar.high=102.2
    later=next(b for b in c['stocks']['AAA'] if b.timestamp==known+timedelta(minutes=1))
    later.open=98;later.high=99;later.low=97;later.close=98
    assert simulate_trade(c,leader,a,known,'bullish',s)['reason']=='stop_gap'


def test_no_future_price_can_change_frozen_ranking():
    c=context();known=START+timedelta(minutes=5);before=ranking(c,known,'bullish')
    for rows in c['stocks'].values():
        for b in rows:
            if b.timestamp>=known:b.open=1000;b.high=1001;b.low=999;b.close=1000
    assert ranking(c,known,'bullish')==before


def test_universe_dedup_exclusions_and_ambiguous_isin():
    text='Symbol,Series,ISIN Code\nAAA,EQ,I1\nAAA,EQ,I1\nBBB,BE,I2\nCCC,RR,I3\nDDD,EQ,I4\n'
    master=[dict(isin='I1',series='EQ',security_id='1',tick_size=.05)]
    u=parse_universe(text,'test',master)
    assert (u['total'],u['included'],u['excluded'],u['unresolved'])==(4,1,2,1)
    with pytest.raises(ValueError,match='Resolve'):members(u)
    with pytest.raises(ValueError,match='Conflicting'):parse_universe(text+'AAA,EQ,OTHER\n','test',master)


def test_history_chunks_are_cached_and_immutable(tmp_path):
    data=StockData(Store(tmp_path));rows=context()['nifty'];calls=[]
    def fetch():calls.append(1);return rows
    first=data.chunk('key',fetch);assert data.chunk('key',fetch)==first and len(calls)==1
    assert data.read(first)==rows


class Market:
    def __init__(self,c,clock):self.c=c;self.clock=clock;self.message='ready'
    def context(self,asof):return self.c
    def repair(self,c,*a):return c
    def quote(self,sid):return dict(ltp=102,bid=101.99,ask=102.01,time=self.clock().isoformat(),received_at=self.clock().isoformat())
    def close(self):pass


class Broker:
    account='test'
    def __init__(self):self.sent=[];self.super=[];self.book=[];self.tradebook=[];self.net=0;self.cancelled=[];self.uncertain=False
    def positions(self):return [dict(securityId='100',exchangeSegment='NSE_EQ',productType='INTRADAY',netQty=self.net)]
    def orders(self):return self.book
    def super_orders(self):return self.super
    def call(self,*a):return self.tradebook
    def stock_margin(self,*a):return dict(required=100,available=100000)
    def super_submit(self,t):
        self.sent.append(deepcopy(t));row=dict(orderId='1',correlationId=t['correlation'],securityId=t['security_id'],exchangeSegment='NSE_EQ',productType='INTRADAY',transactionType='BUY',orderStatus='PENDING',legDetails=[dict(orderId='2',legName='TARGET_LEG',orderStatus='PENDING'),dict(orderId='3',legName='STOP_LOSS_LEG',orderStatus='PENDING')])
        self.super.append(row);self.book.append(dict(row))
        if self.uncertain:raise BrokerError('Connection failed')
        return dict(orderId='1')
    def super_target(self,*a):pass
    def super_cancel(self,oid,leg):self.cancelled.append(leg)
    def equity_quotes(self,ids):return {}
    def stock_exit(self,intent):self.sent.append(deepcopy(intent));return dict(orderId='4')


from app.dhan import BrokerError


def live_env(tmp_path,mode='paper'):
    c=context();s=settings();at=[START+timedelta(minutes=5)];b=Broker();store=Store(tmp_path)
    u=dict(name='test',rows=c['members'],unresolved=0);store.put('stock_universe','u',u)
    ex=StockExecutor(store,lambda:b,lambda:at[0],lambda *a:Market(c,lambda:at[0]))
    req=StockStartRequest(universe_id='u',mode=mode,settings=s,live_confirmation='LIVE' if mode=='live' else '')
    r=ex.arm(req);return ex,r,b,at,c,s


@pytest.mark.parametrize('mode',['paper','live'])
def test_stock_orders_start_at_plus_one_second(tmp_path,mode):
    ex,r,b,at,c,s=live_env(tmp_path,mode);ex.step(r)
    assert r['current'] is None and not b.sent
    at[0]+=timedelta(seconds=1);ex.step(r)
    assert r['current']['submitted_at'][11:19]=='09:30:01'
    if mode=='live':assert len(b.sent)==1 and r['current']['qty']==0
    else:assert r['current']['qty']>0 and not b.sent


def test_uncertain_entry_is_never_resubmitted(tmp_path):
    ex,r,b,at,c,s=live_env(tmp_path,'live');at[0]+=timedelta(seconds=1);b.uncertain=True
    with pytest.raises(BrokerError):ex.step(r)
    assert len(b.sent)==1 and r['current']
    ex.step(r);assert len(b.sent)==1


def test_partial_fills_deduplicate_and_external_inventory_blocks(tmp_path):
    ex,r,b,at,c,s=live_env(tmp_path,'live');at[0]+=timedelta(seconds=1);ex.step(r)
    f=dict(orderId='1',exchangeTradeId='a',securityId='100',exchangeSegment='NSE_EQ',productType='INTRADAY',transactionType='BUY',tradedQuantity=10,tradedPrice=102)
    b.tradebook=[f];b.net=10;ex.step(r);cash=r['current']['cash'];ex.step(r)
    assert r['current']['qty']==10 and r['current']['cash']==cash
    b.net=11
    with pytest.raises(BrokerError,match='position differs'):ex.step(r)


def test_cancel_must_reconcile_before_manual_exit(tmp_path):
    ex,r,b,at,c,s=live_env(tmp_path,'live');at[0]+=timedelta(seconds=1);ex.step(r)
    b.tradebook=[dict(orderId='1',exchangeTradeId='a',securityId='100',exchangeSegment='NSE_EQ',productType='INTRADAY',transactionType='BUY',tradedQuantity=10,tradedPrice=102)]
    b.net=10;r['exit_requested']=True
    ex.step(r);ex.step(r);assert len(b.sent)==1 and b.cancelled
    # A target triggered during cancellation must not be followed by a duplicate manual sell.
    b.super[0]['legDetails'][0]['orderStatus']='TRIGGERED';ex.step(r)
    assert len(b.sent)==1


def test_stock_daily_limits_and_exit_request_before_entry(tmp_path):
    ex,r,b,at,c,s=live_env(tmp_path);r['realized']=-3000;ex.step(r)
    assert r['status']=='closed' and not b.sent


def test_equity_feed_segment_and_minute_coverage():
    now=START.replace(minute=30,second=20);feed=EquityFeed(None,['100'],lambda:now,start=False);feed.since=START.replace(minute=30,second=0)
    packet=bytearray(162);struct.pack_into('<BHBI',packet,0,8,162,1,100);struct.pack_into('<f',packet,8,102);struct.pack_into('<I',packet,14,int(now.timestamp()))
    feed.receive(bytes(packet));assert not feed.snapshot(now)[1]
    assert len(feed.snapshot(now+timedelta(minutes=1))[1])==1
    feed.invalid.add(now.replace(second=0));assert not feed.snapshot(now+timedelta(minutes=1))[1]


def test_super_order_adapter_payload_and_no_plain_entry_fallback(tmp_path):
    seen=[]
    def handler(req):seen.append((req.url.path,json.loads(req.content)));return httpx.Response(200,json=dict(orderId='1'))
    b=StockBroker(dict(client_id='123',access_token='fake'),tmp_path,httpx.MockTransport(handler))
    b.super_submit(dict(correlation='c',side=-1,security_id='100',quantity=5,entry_limit=100,stop=101,target=98))
    assert seen[0][0]=='/v2/super/orders' and seen[0][1]['transactionType']=='SELL'
    assert seen[0][1]['exchangeSegment']=='NSE_EQ' and seen[0][1]['productType']=='INTRADAY'
    b.http.close()


def test_stock_api_defaults_auth_and_engine_exclusion(tmp_path):
    from app.main import create_app
    app=create_app(tmp_path,start_worker=False)
    with TestClient(app) as c:
        assert c.get('/api/stocks/state').status_code==401
        c.headers['X-Condor-Request']='1';c.post('/api/login',json={'password':(tmp_path/'admin-password.txt').read_text()})
        state=c.get('/api/stocks/state').json();assert state['engine']=='stocks' and state['settings']['max_trades']==3
        app.state.store.put('stock_session','active',dict(id='active',status='recovery'))
        assert c.post('/api/engine',json={'engine':'options'}).status_code==400


def test_fresh_setups_after_exit_and_daily_trade_cap():
    from test_price_action import bars
    c=context();s=settings()
    # First stock position stops during the entry minute; a wholly new Nifty
    # move/sweep/reversal follows after the position is flat.
    c['stocks']['AAA'][15].low=99
    fresh=bars([(25010,25012,24998,25000),(25000,25020,24999,25015),
                (25015,25030,25010,25025),(25025,25027,24995,25002),(25002,25031,25000,25028)],start=START.replace(minute=32))
    lookup={b.timestamp:b for b in fresh}
    c['nifty']=[lookup.get(b.timestamp,b) for b in c['nifty']]
    c['stocks']['AAA'][19]=Bar(timestamp=START.replace(minute=34),open=101.4,high=101.5,low=100.4,close=100.5)
    c['stocks']['AAA'][20]=Bar(timestamp=START.replace(minute=35),open=100.5,high=101.3,low=100.4,close=101)
    c['stocks']['AAA'][21]=Bar(timestamp=START.replace(minute=36),open=101,high=102.2,low=100.5,close=102)
    result=replay_day(c,START.date(),s)
    assert len(result['trades'])==2
    assert result['trades'][1]['nifty_confirmation']['initial_start']>result['trades'][0]['exit_time']
    s.max_trades=1
    assert len(replay_day(c,START.date(),s)['trades'])==1
    s.max_trades=3;s.daily_loss_limit=10
    assert len(replay_day(c,START.date(),s)['trades'])==1


def test_stock_confirmation_deadline_and_latest_opposite():
    c=context();after=START.replace(minute=29);rows=c['stocks']['AAA']
    assert stock_confirmation(rows,START.date(),'bullish',after,after)[0] is None
    assert stock_confirmation(rows,START.date(),'bullish',after,after+timedelta(minutes=1))[0]==after+timedelta(minutes=1)
    # Raise the most recent red high; the earlier lower red is not used.
    rows[12].high=103
    assert stock_confirmation(rows,START.date(),'bullish',after,after+timedelta(minutes=1))[0] is None


def test_history_backtest_api_roundtrip_preserves_universe_and_csv(tmp_path):
    from app.main import create_app
    from app.stock_backtest import run_stock_backtest
    from app.models import now_ist
    app=create_app(tmp_path,start_worker=False);store=app.state.store;data=app.state.stock_data;cdata=context()
    universe=dict(name='Fixture',rows=cdata['members'],unresolved=0,included=2,excluded=0,total=2,membership_note='Test universe')
    ds=dict(name='Fixture stocks',universe_id='u',universe=universe,start=str(START.date()),end=str(START.date()),issues=[],source='dhan_equity',status='complete',stocks={})
    ds['nifty_daily']=data.chunk('nd',lambda:[cdata['previous_nifty']]);ds['nifty_minute']=data.chunk('nm',lambda:cdata['nifty'])
    for symbol in cdata['stocks']:
        ds['stocks'][symbol]=dict(daily=data.chunk(symbol+'d',lambda symbol=symbol:[cdata['previous'][symbol]]),minute=data.chunk(symbol+'m',lambda symbol=symbol:cdata['stocks'][symbol]))
    store.put('stock_universe','u',universe);store.put('stock_dataset','d',ds)
    result=run_stock_backtest(data,ds,settings());assert result['metrics']['trades']==1
    result['dataset_id']='d';store.put('stock_backtest','r',result)
    with TestClient(app) as client:
        client.headers['X-Condor-Request']='1';client.post('/api/login',json={'password':(tmp_path/'admin-password.txt').read_text()})
        state=client.get('/api/stocks/state');assert state.status_code==200 and state.json()['universes'][0]['included']==2
        assert client.get('/api/stocks/backtests/r').json()['trades'][0]['symbol']=='AAA'
        exported=client.get('/api/stocks/backtests/r/csv');assert 'minute_open_proxy' in exported.text and '09:30:01' in exported.text


def test_delayed_candle_wait_does_not_force_recovery(tmp_path):
    ex,r,b,at,c,s=live_env(tmp_path)
    def delayed(row):raise MissingPatternData('09:29 candle not yet published')
    ex.step=delayed
    ex.stop.wait=lambda seconds:ex.stop.set()
    ex.run()
    saved=ex.store.get('stock_session',r['id'])
    assert saved['status']=='warming' and 'Waiting for complete' in saved['message']
    assert not b.sent


def test_paper_exit_resets_after_flat_without_reusing_old_nifty_signal(tmp_path):
    ex,r,b,at,c,s=live_env(tmp_path);at[0]+=timedelta(seconds=1);ex.step(r)
    assert r['current']['qty']>0
    at[0]=START.replace(minute=31,second=5)
    market=ex.markets[r['id']]
    market.quote=lambda sid:dict(ltp=99.5,bid=99.5,ask=99.6,time=at[0].isoformat(),received_at=at[0].isoformat())
    ex.step(r)
    assert r['current'] is None and len(r['trades'])==1 and r['trades'][0]['reason']=='stop'
    assert r['scan_start'][11:19]=='09:32:00'
    ex.step(r)
    assert r['current'] is None and not b.sent


def test_broker_bracket_exit_uses_fills_and_finishes_flat(tmp_path):
    ex,r,b,at,c,s=live_env(tmp_path,'live');at[0]+=timedelta(seconds=1);ex.step(r)
    quantity=r['current']['quantity'];b.net=quantity
    b.tradebook=[dict(orderId='1',exchangeTradeId='entry',securityId='100',exchangeSegment='NSE_EQ',productType='INTRADAY',transactionType='BUY',tradedQuantity=quantity,tradedPrice=102)]
    b.super[0]['orderStatus']='TRADED';b.book[0]['orderStatus']='TRADED';ex.step(r)
    assert r['current']['qty']==quantity
    b.tradebook.append(dict(orderId='2',exchangeTradeId='exit',securityId='100',exchangeSegment='NSE_EQ',productType='INTRADAY',transactionType='SELL',tradedQuantity=quantity,tradedPrice=105))
    b.net=0;b.super[0]['orderStatus']='CLOSED';b.super[0]['legDetails'][0]['orderStatus']='TRIGGERED';b.super[0]['legDetails'][1]['orderStatus']='CANCELLED'
    ex.step(r)
    assert r['current'] is None and len(r['trades'])==1 and r['realized']>0
    assert len(b.sent)==1


def test_stock_session_restart_requires_explicit_resume(tmp_path):
    ex,r,b,at,c,s=live_env(tmp_path)
    ex.stop.set();ex.launch()
    stored=ex.store.get('stock_session',r['id'])
    assert stored['status']=='recovery'
    ex.step(stored);assert stored['current'] is None and not b.sent
    ex.shutdown()
