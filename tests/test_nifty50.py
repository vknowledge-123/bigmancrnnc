from copy import deepcopy
from datetime import timedelta
import time
import pytest
from fastapi.testclient import TestClient
from app.models import Bar
from app.stock_models import StockSettings,StockStartRequest,stock_defaults
from app.stock_data import nifty50_source,resolve_nifty50,validate_engine_universe,members
from app.stock_strategy import ranking,entry_confirmation,risk_plan
from app.stock_backtest import replay_day
from app.stock_execution import StockExecutor
from app.store import Store
from test_stocks import context,settings,Market,Broker,START


def master():
    return [dict(trading_symbol=s,series='EQ',exchange_segment='NSE_EQ',security_id=str(100+i),
                 isin='ISIN'+str(i),tick_size=.05,name=s+' LIMITED') for i,s in enumerate(nifty50_source()['symbols'])]


def fixture(bear=False):
    c=context(bear);u=resolve_nifty50(master());original=deepcopy(c)
    c.update(stocks={},previous={},members=members(u))
    for i,m in enumerate(c['members']):
        symbol=m['symbol'];template='AAA' if i==0 else 'BBB'
        c['stocks'][symbol]=deepcopy(original['stocks'][template])
        c['previous'][symbol]=deepcopy(original['previous'][template])
    # No stock confirmation at all: direct entry must still follow Nifty.
    for b in c['stocks']['INFY']:
        b.open=b.close=98 if bear else 102;b.high=b.close+.2;b.low=b.close-.2
    s=stock_defaults('nifty50');s.nifty=settings().nifty;s.slippage_bps=0;s.nifty_cost_sl_points=0
    return c,u,s


def test_snapshot_exact_symbols_and_mapping_fail_closed():
    source=nifty50_source();assert len(source['symbols'])==len(set(source['symbols']))==50
    assert {'M&M','BAJAJ-AUTO','TMPV','BSE','NESTLEIND'}<=set(source['symbols'])
    u=resolve_nifty50(master());validate_engine_universe(u,'nifty50')
    assert u['included']==50 and not u['unresolved']
    for rows in (master()[:-1],master()+[master()[0]]):
        bad=resolve_nifty50(rows)
        with pytest.raises(ValueError,match='Resolve'):members(bad)
    bad=deepcopy(u);bad['rows'][1]['security_id']=bad['rows'][0]['security_id']
    with pytest.raises(ValueError,match='Duplicate'):members(bad)
    with pytest.raises(ValueError,match='belonging'):validate_engine_universe(u,'stocks')


@pytest.mark.parametrize('bear',[False,True])
def test_direct_replay_entry_uses_nifty_signal_without_stock_breakout(bear):
    c,u,s=fixture(bear);known=START+timedelta(minutes=5)
    bias='bearish' if bear else 'bullish'
    selected,_=ranking(c,known,bias);assert selected['symbol']=='INFY'
    k,a=entry_confirmation(c['stocks']['INFY'],START.date(),bias,known,known,s)
    assert k==known and a['rule']=='nifty_signal'
    day=replay_day(c,START.date(),s);assert len(day['trades'])==1
    t=day['trades'][0];assert t['entry_time'].endswith('09:30:01+05:30')
    assert t['side']==(-1 if bear else 1)
    assert t['stock_confirmation']['candle']['timestamp']<t['entry_price_bar_time']
    s.entry_trigger='stock_confirmation'
    assert not replay_day(c,START.date(),s)['trades']


def test_ranking_future_changes_missing_competitor_and_signed_leader():
    c,u,s=fixture();known=START+timedelta(minutes=5);before=ranking(c,known,'bullish')
    for rows in c['stocks'].values():
        for b in rows:
            if b.timestamp>=known:b.open=b.close=300;b.high=301;b.low=299
    assert ranking(c,known,'bullish')==before
    assert ranking(c,known,'bearish')[0] is None
    c['stocks']['NESTLEIND']=[b for b in c['stocks']['NESTLEIND'] if b.timestamp!=known-timedelta(minutes=1)]
    with pytest.raises(ValueError,match='Missing ranking'):ranking(c,known,'bullish')


@pytest.mark.parametrize('mode',['paper','live'])
@pytest.mark.parametrize('bear',[False,True])
def test_executor_direct_entry_timing_and_no_duplicate_submission(tmp_path,mode,bear):
    c,u,s=fixture(bear);clock=[START+timedelta(minutes=5)];b=Broker();store=Store(tmp_path)
    store.put('stock_universe','u',u)
    ex=StockExecutor(store,lambda:b,lambda:clock[0],lambda *a:Market(c,lambda:clock[0]))
    r=ex.arm(StockStartRequest(universe_id='u',mode=mode,settings=s,live_confirmation='LIVE'))
    ex.step(r);assert not r['current'] and not b.sent
    clock[0]+=timedelta(seconds=1);ex.step(r)
    assert r['engine']=='nifty50' and r['current']['symbol']=='INFY'
    assert r['current']['side']==(-1 if bear else 1)
    assert r['current']['stock_confirmation']['rule']=='nifty_signal'
    assert len(b.sent)==(1 if mode=='live' else 0)
    if mode=='live':b.super[0]['transactionType']='SELL' if bear else 'BUY'
    ex.step(r);assert len(b.sent)==(1 if mode=='live' else 0)


def test_two_filled_trades_stop_and_cannot_rearm_through_other_profile(tmp_path):
    c,u,s=fixture();clock=[START+timedelta(minutes=5)];b=Broker();store=Store(tmp_path)
    store.put('stock_universe','u',u);store.put('stock_universe','old',dict(u,engine='stocks'))
    ex=StockExecutor(store,lambda:b,lambda:clock[0],lambda *a:Market(c,lambda:clock[0]))
    r=ex.arm(StockStartRequest(universe_id='u',settings=s));r['trades']=[{'pnl':0},{'pnl':0}]
    ex.step(r);assert r['status']=='closed' and not b.sent
    with pytest.raises(ValueError,match='daily stock session'):
        ex.arm(StockStartRequest(universe_id='old',settings=StockSettings()))


def test_replay_two_trades_needs_fresh_nifty_pattern(monkeypatch):
    from app import stock_backtest as module
    c,u,s=fixture();s.reentry_rule_version=0;scans=[]
    def signal(*args,**kw):
        cursor=kw['scan_start'];scans.append(cursor)
        return cursor+timedelta(minutes=1),dict(bias='bullish')
    def simulated(context,selected,confirmation,known,bias,settings,realized):
        return dict(pnl=10,exit_time=(known+timedelta(minutes=1)).isoformat())
    monkeypatch.setattr(module,'first_entry',signal);monkeypatch.setattr(module,'simulate_trade',simulated)
    r=replay_day(c,START.date(),s)
    assert len(r['trades'])==2 and r['reason']=='Trade limit'
    assert scans[1]>START.fromisoformat(r['trades'][0]['exit_time'])


def test_defaults_percentage_protection_and_profile_isolation(tmp_path):
    from app.main import create_app
    s=stock_defaults('nifty50');assert (s.max_trades,s.stop_loss_pct,s.target_pct,s.cost_sl_trigger_r)==(2,.7,1.8,2)
    assert s.nifty.bias_rule_version==2
    for side,expected in [(1,(993,1018,1014)),(-1,(1007,982,986))]:
        p=risk_plan(1000,side,context()['stocks']['AAA'][0],.05,s)
        assert (p['stop'],p['target'],p['cost_sl_trigger'])==expected
    app=create_app(tmp_path,start_worker=False)
    with TestClient(app) as client:
        assert client.get('/api/stocks/state?engine=nifty50').status_code==401
        client.headers['X-Condor-Request']='1';client.post('/api/login',json={'password':(tmp_path/'admin-password.txt').read_text()})
        original=client.get('/api/stocks/state').json()['settings']
        new=client.get('/api/stocks/state?engine=nifty50').json()['settings']
        assert new['max_trades']==2 and new['entry_trigger']=='nifty_signal'
        new['target_pct']=2.1;assert client.post('/api/stocks/settings',json=new).status_code==200
        assert client.get('/api/stocks/state').json()['settings']==original
        assert client.get('/api/stocks/state?engine=nifty50').json()['settings']['target_pct']==2.1
        assert client.post('/api/engine',json={'engine':'nifty50'}).status_code==200
        app.state.store.put('stock_session','active',dict(status='warming'))
        assert client.post('/api/engine',json={'engine':'options'}).status_code==400
