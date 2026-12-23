from datetime import timedelta

import pytest

from app.models import Bar
from app.nifty_buy import BuyControls
from app.nifty_buy_backtest import run
from app.nifty_buy_minutes import BuyMinutes
from app.nifty_buy_risk import InvalidStop, position_size
from test_api_dhan import client
from test_nifty_buy import START, env, history, settings


@pytest.mark.parametrize('mode',['spot','swing_spot'])
def test_old_profile_loads_premium_sl_but_stale_submissions_cannot_arm(client,mode):
    c,app=client
    prefix='/api/nifty-buy'
    assert BuyControls().stop_mode=='swing_premium'
    app.state.store.put('nifty_buy_settings','default',dict(stop_mode=mode,swing_buffer=3.5))
    saved=c.get(prefix+'/state').json()['settings']
    assert saved['stop_mode']=='swing_premium' and saved['swing_buffer']==3.5
    assert c.post(prefix+'/settings',json=dict(stop_mode=mode)).status_code==422
    assert c.post(prefix+'/sessions',json=dict(settings=dict(saved,stop_mode=mode))).status_code==422


def test_nov17_sizing_uses_the_active_stop_even_with_manual_cap():
    plan=dict(initial_stop_basis='premium',initial_stop=96.30)
    s=settings(option_lots=10,option_premium_budget=500000)
    order=position_size(plan,109.15455,65,s)
    assert order['lots']==3 and order['quantity']==195
    assert order['planned_risk']==pytest.approx(2506.63725)
    assert order['sizing_stop']==plan['initial_stop'] and not order['sizing_estimate']
    with pytest.raises(InvalidStop,match='premium stop'):
        position_size(dict(plan,initial_stop_basis='spot'),109.15455,65,s)


@pytest.mark.parametrize('bear',[True,False])
@pytest.mark.parametrize('gap',[True,False])
def test_premium_alone_triggers_replay_exit(bear,gap):
    d=history(bear)
    s=settings(backtest_direction='bearish' if bear else 'bullish')
    # The old 30-point spot stop would trigger during the entry minute.
    if bear:d.spot[1].high=25050
    else:d.spot[1].low=24950
    d.spot[2].low,d.spot[2].high=24999,25001
    p=d.options[5 if bear else 4]
    p.low=100
    if gap:p.open=110
    t,=run(d,s)['sessions'][0]['trades']
    assert t['exit_price_bar_time']==p.timestamp.isoformat()
    assert t['sizing_stop']==t['initial_stop']==120
    assert t['exit']==(110 if gap else 120)
    assert t['reason']==('stop_gap' if gap else 'stop')


def test_option_stop_survives_missing_spot_history(tmp_path):
    ex,r,b,clock=env(tmp_path)
    clock[0]+=timedelta(seconds=1)
    ex.step(r)
    cache=ex.buy_minutes=BuyMinutes(b,dict(security_id='900'),START.date())
    stamp=START+timedelta(minutes=1)
    opt=Bar(timestamp=stamp,open=149,high=162,low=115,close=153)
    cache.poll=lambda now:({}, {stamp:opt},'waiting for spot')
    clock[0]=stamp+timedelta(minutes=1)
    ex.step(r)
    assert r['trades'][0]['reason']=='stop' and not b.sent


def test_mock_live_uses_fill_price_for_stop_without_spot(tmp_path):
    ex,r,b,clock=env(tmp_path,'live','bearish')
    clock[0]+=timedelta(seconds=1)
    ex.step(r)
    b.net=10
    b.book[0]['orderStatus']='TRADED'
    b.tradebook=[dict(orderId='1',exchangeTradeId='a',securityId='900',exchangeSegment='NSE_FNO',
                      productType='INTRADAY',transactionType='BUY',tradedQuantity=10,tradedPrice=149.95)]
    b.nifty=25035
    ex.step(r)
    assert len(b.sent)==1 and r['current']['sizing_stop']==r['current']['stop']==119.95
    assert r['current']['filled_risk']==pytest.approx(300)
    original=b.quotes
    b.quotes=lambda ids:{'900':original(ids)['900']}
    b.premium=119.95
    ex.step(r)
    ex.step(r)
    assert r['current']['exit_reason']=='stop' and len(b.sent)==2
    assert b.sent[-1]['quantity']==10
