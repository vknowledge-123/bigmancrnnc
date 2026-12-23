"""A rejected initial setup leaves other independently enabled signals available."""
from datetime import timedelta

import pytest

from app.models import Bar
from app.nifty_bias import first_entry
from app.nifty_buy import signal_for
from app.nifty_buy_backtest import run
from app.nifty_buy_minutes import BuyMinutes
from app.nifty_buy_risk import MINUTE
from test_nifty_buy import env
from test_nifty_sweep_premium import gap_setup, OPEN


def two_signals(bear):
    d,s=gap_setup(bear)
    direction='bearish' if bear else 'bullish'
    s.entry_setups=['gap_retracement_'+direction,'gap_anchor_'+direction]
    s.nifty.exit_time='09:22'
    s.risk_per_trade=200
    # Colour reversal at 09:17 is also the first move of the anchor setup.
    # Retest at 09:18, deeper extreme at 09:19, breakout at 09:20.
    levels=[(-25,10,-30,8),(8,9,-12,-10),(-10,14,-18,10),
            (10,11,-21,-18),(-18,2,-24,0),(0,20,-5,15),(15,180,-80,150)]
    option=d.options[0]
    d.spot=[];d.options=[]
    for i,(o,h,l,c) in enumerate(levels):
        if bear:o,h,l,c=-o,-l,-h,-c
        stamp=OPEN+i*MINUTE
        d.spot.append(Bar(timestamp=stamp,open=25000+o,high=25000+h,low=25000+l,close=25000+c))
        low=[90,110,80,125,142,137,95][i]
        # Both reversal signals select the same 25,000 CE or PE.
        d.options.append(option.model_copy(update={'timestamp':stamp,'low':low,'strike':25000}))
    return d,s


@pytest.mark.parametrize('bear',[False,True])
@pytest.mark.parametrize('case',['disabled','invalidated','over_budget'])
def test_replay_preserves_anchor_and_uses_closed_retest_extreme(bear,case):
    d,s=two_signals(bear)
    if case=='disabled':s.entry_setups.pop(0)
    if case=='invalidated':
        if bear:d.spot[1].high=25031
        else:d.spot[1].low=24969
    day=run(d,s)['sessions'][0]
    trade,=day['trades']
    assert trade['setup']==s.entry_setups[-1] and not trade['reentry']
    assert trade['entry_time']==(OPEN+6*MINUTE+timedelta(seconds=1)).isoformat()
    assert trade['swing_time']==d.spot[4].timestamp.isoformat()
    assert trade['swing_source']=='gap_anchor_retest'
    assert trade['initial_stop']==trade['sizing_stop']==140
    assert trade['risk_per_lot']==100
    if case=='over_budget':
        failed,=day['entry_rejections']
        assert failed['setup']==s.entry_setups[0] and failed['size']['risk_per_lot']==(620 if bear else 720)
    elif case=='invalidated':
        if bear:
            assert trade['nifty_confirmation']['gap_invalidation'] is None
            assert day['entry_rejections'][0]['size']['risk_per_lot']==420
        else:assert trade['nifty_confirmation']['gap_invalidation']['time']==d.spot[1].timestamp.isoformat()
    d.options.pop(4)
    assert run(d,s)['sessions'][0]['status']=='incomplete'


@pytest.mark.parametrize('bear',[True,False])
@pytest.mark.parametrize('mode',['live','paper'])
def test_failed_initial_size_then_good_anchor_in_execution(tmp_path,bear,mode):
    d,s=two_signals(bear)
    ex,r,b,clock=env(tmp_path,mode,'bearish' if bear else 'bullish',signal_close=d.spot[2].close)
    r['settings']=s.model_dump(mode='json')
    r.pop('manual_signal_time',None)
    market=ex.market_factory(b,[],OPEN.date(),ex.clock)
    market.context=lambda now:dict(nifty=d.spot,nifty_daily=d.daily,previous_nifty=d.daily[-1])
    ex.markets[r['id']]=market
    cache=ex.buy_minutes=BuyMinutes(b,dict(security_id='900'),OPEN.date())
    cache.poll=lambda now:({}, {v.timestamp:v for v in d.options if v.timestamp+MINUTE<=now}, '')
    clock[0]=OPEN+3*MINUTE+timedelta(seconds=1)
    ex.step(r)
    assert r['status']=='watching' and len(r['entry_rejections'])==1
    assert not r['current'] and not r['trades'] and not b.sent
    clock[0]=OPEN+6*MINUTE-timedelta(seconds=1)
    ex.step(r)
    assert not r['current'] and not r.get('setup') and not b.sent
    clock[0]+=timedelta(seconds=2)
    ex.step(r)
    assert r['current']['nifty_confirmation']['entry_setup']==s.entry_setups[-1]
    assert r['current']['sizing_stop']==140
    assert not r['current']['reentry'] and len(b.sent)==(mode=='live')


@pytest.mark.parametrize('bear',[True,False])
def test_unfilled_attempt_keeps_other_opening_setups_and_skips_stale_signals(bear):
    d,s=two_signals(bear)
    # A different attempt ended at 09:17, after the 09:16 retracement.
    args=d.spot,d.daily,OPEN.date(),s.nifty
    at,a=first_entry(*args,asof=OPEN+6*MINUTE,allowed_setups=s.entry_setups,resume_after=OPEN+2*MINUTE)
    assert at==OPEN+3*MINUTE and a['entry_setup']==s.entry_setups[0]
    at,a=first_entry(*args,asof=OPEN+6*MINUTE,allowed_setups=s.entry_setups,resume_after=at)
    assert at==OPEN+6*MINUTE and a['entry_setup']==s.entry_setups[1]
    assert signal_for(d.spot,d.daily,OPEN.date(),s,[],at,resume_after=at)[0] is None
