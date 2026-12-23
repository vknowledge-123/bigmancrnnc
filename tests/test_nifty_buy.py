from datetime import timedelta
from types import SimpleNamespace
import time

import pytest

from app.dhan import BrokerError
from app.models import Bar, OptionBar, Dataset
from app.nifty_buy import BuyControls, snapshot, option_key, signal_for
from app.nifty_buy_api import BuyStart
from app.nifty_buy_backtest import run
from app.nifty_buy_execution import select_contract
from app.stock_execution import StockExecutor
from app.stock_models import stock_defaults
from app.store import Store
from test_api_dhan import client
from test_stock_options import OptionsBroker
from test_stocks import START, context


def settings(**kw):
    controls=BuyControls(**dict(dict(sizing_mode='manual',stop_mode='premium',backtest_direction='bullish',backtest_entry_time='09:25'),**kw))
    cash=stock_defaults('nifty50')
    cash.slippage_bps=cash.fee_per_order=cash.turnover_cost_bps=0
    cash.max_trades=1
    return snapshot(cash,controls)


def history(bear=False):
    spot=[]
    premiums=[]
    for i in range(-1,6):
        stamp=START+timedelta(minutes=i)
        bar=Bar(timestamp=stamp,open=25000,high=25001,low=24999,close=25000)
        if i==1:
            if bear:bar.low=24850
            else:bar.high=25150
        spot.append(bar)
        for strike,kind in [(24900,'CE'),(25100,'PE')]:
            premiums.append(OptionBar(timestamp=stamp,open=150,high=240,low=140,close=200 if i==1 else 150,
                expiry=START.date(),strike=strike,option_type=kind,lot_size=10))
    return Dataset(name='Test Nifty',daily=[context()['previous_nifty']],spot=spot,options=premiums)


@pytest.mark.parametrize('bear',[False,True])
def test_fixed_itm_spot_target_premium_pnl(bear):
    s=settings(backtest_direction='bearish' if bear else 'bullish')
    r=run(history(bear),s)
    t=r['sessions'][0]['trades'][0]
    assert t['entry_time'].endswith('09:25:01+05:30') and t['reason']=='target'
    assert (t['strike'],t['option_type'])==((25100,'PE') if bear else (24900,'CE'))
    assert (t['stop'],t['target'])==((120,24850) if bear else (120,25150))
    assert t['pnl']==500 and t['exit']==200 and r['metrics']['win_rate']==100
    assert t['quantity']==10 and t['side']==1


@pytest.mark.parametrize('close,ce,pe',[
    (25000,24900,25100),(25000.05,25000,25100),(25025,25000,25100),
    (25101,25100,25200),(25194,25100,25200),(25976.15,25900,26000),
    (25250,25200,25300),(25250.75,25200,25300),(25299.95,25200,25300),
    (25300,25200,25400)])
def test_nearest_strictly_itm_full_hundred_strikes(close,ce,pe):
    assert option_key(close,'bullish')==(ce,'CE')
    assert option_key(close,'bearish')==(pe,'PE')
    assert ce%100==pe%100==0
    assert 0<close-ce<=100 and 0<pe-close<=100


def test_incomplete_fixed_contract_and_stop_first():
    d=history()
    d.options[4].low=120
    s=settings()
    t=run(d,s)['sessions'][0]['trades'][0]
    assert t['reason']=='stop'
    d.options=[p for p in d.options if p.timestamp!=START+timedelta(minutes=1) or p.option_type!='CE']
    result=run(d,s)
    assert result['metrics']['net_pnl'] is None and result['metrics']['incomplete']==1
    assert '24900 CE' in result['sessions'][0]['reason']


def test_entry_price_does_not_select_strike_and_limits_apply():
    d=history()
    d.spot[1]=Bar(timestamp=START,open=25070,high=25071,low=25069,close=25070)
    s=settings(stop_points=20,target_points=80)
    t=run(d,s)['sessions'][0]['trades'][0]
    assert t['strike']==24900 and t['stop']==130 and t['target']==25150
    assert run(d,settings(option_premium_budget=1499))['metrics']['skipped']==1
    s.max_holding_minutes=1
    assert run(d,s)['sessions'][0]['trades'][0]['reason']=='max_holding_time'


def test_cash_setups_and_bias_pass_through():
    cash=stock_defaults('nifty50')
    cash.nifty.bias_rule_version=1
    cash.nifty.entry_time='09:25'
    cash.entry_setups=['sweep_bullish']
    c=context()
    def scan():
        s=snapshot(cash,BuyControls())
        return signal_for(c['nifty'],[c['previous_nifty']],START.date(),s,[],START+timedelta(minutes=5))
    known,audit=scan()
    assert known==START+timedelta(minutes=5) and audit['entry_setup']=='sweep_bullish'
    cash.entry_setups=[]
    assert scan()[0] is None


def test_reentry_requires_fresh_nifty_breakout_after_stop():
    s=settings()
    s.max_trades=2
    d=history()
    d.spot[1].low=24950
    d.options[2].low=119
    d.spot[2].high=25002
    d.spot[2].close=24999
    d.spot[3].high=25005
    d.spot[3].close=25004
    d.spot[4].high=25150
    d.options.extend([p.model_copy(update=dict(strike=25000)) for p in d.options if p.option_type=='CE'])
    trades=run(d,s)['sessions'][0]['trades']
    assert [t['reason'] for t in trades]==['stop','target']
    assert [t['strike'] for t in trades]==[24900,25000]
    assert trades[1]['entry_time'].endswith('09:28:01+05:30') and trades[1]['reentry']
    d.options[2].low=141
    d.spot[1].low=24999
    d.spot[1].high=25150
    assert run(d,s)['metrics']['trades']==1


def env(tmp_path,mode='paper',direction='bullish',*,signal_close=25000):
    at=[START]
    b=OptionsBroker(lambda:at[0])
    b.premium=150
    strike,kind=option_key(signal_close,direction)
    row=dict(security_id='900',expiry=str(START.date()),tick_size=.05,lot_size=10,strike=strike,option_type=kind)
    b.master=lambda:[dict(row,expiry=str(START.date()+timedelta(days=7)),security_id='901'),row]
    history_data=history()
    def market(client,members,day,clock):
        assert members==[]
        return SimpleNamespace(context=lambda now:dict(nifty=history_data.spot,nifty_daily=history_data.daily),close=lambda:None)
    ex=StockExecutor(Store(tmp_path),lambda:b,lambda:at[0],market)
    s=settings(live_direction=direction)
    r=ex.arm(BuyStart(mode=mode,settings=s,live_confirmation='LIVE' if mode=='live' else ''))
    return ex,r,b,at


@pytest.mark.parametrize('mode',['paper','live'])
@pytest.mark.parametrize('direction,strike,half',[('bullish',25200,25250),('bearish',25300,25250)])
def test_hundred_only_contract_across_replay_and_execution(tmp_path,mode,direction,strike,half):
    ex,r,b,at=env(tmp_path,mode,direction)
    data=history(direction=='bearish')
    base=b.master()[1]
    data.spot[0]=data.spot[0].model_copy(update=dict(open=25249,low=25248,high=25251,close=25250.75))
    # Force the entry open and the latest quote to differ from the signal close.
    data.options=[p.model_copy(update=dict(strike=k)) for p in data.options
                  if p.option_type==base['option_type'] for k in (half,strike)]
    s=settings(backtest_direction=direction)
    day=run(data,s)['sessions'][0]
    assert day['trades'][0]['strike']==strike
    market=ex.market_factory(b,[],START.date(),ex.clock)
    market.context=lambda now:dict(nifty=data.spot,nifty_daily=data.daily)
    ex.markets[r['id']]=market
    b.master=lambda:[dict(base,strike=half,security_id='902'),dict(base,strike=strike)]
    at[0]+=timedelta(seconds=1)
    ex.step(r)
    assert r['current']['strike']==strike and r['current']['security_id']=='900'
    assert [o['security_id'] for o in b.sent]==(['900'] if mode=='live' else [])
    data.options=[p for p in data.options if p.strike==half]
    assert run(data,s)['sessions'][0]['status']=='incomplete'


@pytest.mark.parametrize('direction,close,old_strike',[
    ('bullish',25000,24950),('bullish',25976.15,25800),('bearish',25194,25300)])
def test_frozen_outdated_strike_cannot_be_submitted(tmp_path,direction,close,old_strike):
    ex,r,b,at=env(tmp_path,'live',direction)
    ex.step(r)
    r['setup'].update(reference_close=close,strike=old_strike,
                      option_contract=dict(b.master()[1],strike=old_strike))
    at[0]+=timedelta(seconds=1)
    with pytest.raises(BrokerError,match='100-point strike rule'):
        ex.step(r)
    assert not b.sent


@pytest.mark.parametrize('direction',['bullish','bearish'])
def test_paper_exits_only_at_premium_stop_and_keeps_strike(tmp_path,direction):
    ex,r,b,at=env(tmp_path,direction=direction)
    ex.step(r)
    assert not r['current']
    at[0]+=timedelta(seconds=1)
    ex.step(r)
    assert r['current']['security_id']=='900' and r['current']['qty']==10
    b.nifty=24970 if direction=='bullish' else 25030
    ex.step(r)
    assert r['current'] and r['current']['stop']==120.01
    b.premium=100
    b.nifty=25000
    ex.step(r)
    assert not b.sent and not r['current']
    # Paper buys the ask at 150.01 and sells the bid at 100.
    assert r['trades'][0]['reason']=='stop' and r['realized']==-500.10


def test_live_buy_fill_and_sell_only_owned_qty(tmp_path):
    ex,r,b,at=env(tmp_path,'live','bearish')
    at[0]+=timedelta(seconds=1)
    ex.step(r)
    assert b.sent[0]['delta']==10 and r['current']['qty']==0
    b.net=10
    b.book[0]['orderStatus']='TRADED'
    b.tradebook=[dict(orderId='1',exchangeTradeId='a',securityId='900',exchangeSegment='NSE_FNO',
                      productType='INTRADAY',transactionType='BUY',tradedQuantity=10,tradedPrice=150)]
    b.nifty=24850
    ex.step(r)
    ex.step(r)
    assert len(b.sent)==2 and b.sent[-1]['quantity']==10 and b.sent[-1]['exchange_segment']=='NSE_FNO'
    b.net=0
    b.book[-1]['orderStatus']='TRADED'
    b.tradebook.append(dict(b.tradebook[0],orderId='4',exchangeTradeId='b',transactionType='SELL',tradedPrice=220))
    ex.step(r)
    assert r['trades'][0]['reason']=='target' and r['realized']==700


def test_live_uncertain_order_never_replayed_and_missing_strike_rejected(tmp_path):
    ex,r,b,at=env(tmp_path,'live')
    with pytest.raises(BrokerError):select_contract(b,START.date(),24500,'CE')
    at[0]+=timedelta(seconds=2)
    b.uncertain=True
    with pytest.raises(BrokerError):ex.step(r)
    ex.step(r)
    assert len(b.sent)==1


def test_buy_api_snapshot_results_and_guard(client):
    c,app=client
    prefix='/api/nifty-buy'
    assert c.post('/api/engine',json={'engine':'nifty_buy'}).status_code==200
    orig=c.get(prefix+'/state').json()['settings']
    assert orig['stop_points']==30 and orig['target_points']==150
    assert c.post(prefix+'/sessions',json=dict(settings=orig,mode='live')).status_code==400
    s=c.post(prefix+'/settings',json=dict(sizing_mode='manual',stop_mode='premium',backtest_direction='bullish',backtest_entry_time='09:25',stop_points=33)).json()
    assert c.post(prefix+'/sessions',json=dict(settings=orig)).status_code==400
    key=c.post('/api/data/json',json=history().model_dump(mode='json')).json()['dataset_id']
    job=c.post(prefix+'/backtests',json=dict(settings=s,dataset_id=key)).json()
    for _ in range(100):
        status=app.state.store.get('job',job['id'])
        if status['status']!='running':break
        time.sleep(.02)
    assert status['status']=='complete',status
    url=prefix+'/backtests/'+status['result']['nifty_buy_id']
    t=c.get(url).json()['sessions'][0]['trades'][0]
    assert t['initial_stop']==t['sizing_stop']==pytest.approx(t['entry']-33)
    assert '24900,CE' in c.get(url+'/csv').text
    assert 'forced_bullish,1,0,' in c.get(url+'/setups.csv').text
    assert c.get(url+'/daily.csv').text.splitlines()[0].endswith('lot_size')
    old=app.state.store.get('nifty_buy_result',status['result']['nifty_buy_id'])
    groups=old.pop('setup_performance')
    del old['sessions'][0]['trades'][0]['setup']
    app.state.store.put('nifty_buy_result',old['id'],old)
    assert c.get(url).json()['setup_performance']==groups
    assert 'forced_bullish' in c.get(url+'/csv').text
    assert c.get(prefix+'/state').json()['results'][0]['metrics']['trades']==1
