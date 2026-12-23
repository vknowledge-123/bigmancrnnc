from datetime import timedelta

import pytest

from app.early_low_context import last_two_hours
from app.nifty_buy_backtest import run
from app.nifty_buy_minutes import BuyMinutes
from app.nifty_buy_risk import MINUTE
from test_early_long_expanded import OPEN, KEY, prior
from test_early_long_first_green import scan
from test_nifty_buy import env
from test_nifty_sweep_premium import second_gap_setup


def falling_highs():
    previous,rows=prior()
    rows[-18].high=1100
    ctx=last_two_hours(previous,rows,'higher_highs')
    assert ctx['net_rise'] and not ctx['higher_highs']
    return previous,rows,ctx


def test_first_minute_sweep_does_not_need_higher_highs():
    _,rows,ctx=falling_highs()
    low=min(x['price'] for x in ctx['swing_lows'])
    values=[(1060,1065,low-1,low),(low,low+2,low-2,low+1)]
    at,a=scan(values,history=rows)
    assert at==OPEN+2*MINUTE
    assert a['higher_highs_required'] is False
    assert a['activation_reason']=='first_minute_sweeps_latest_two_prior_lows'
    assert scan(values,history=rows,asof=at-timedelta(seconds=1))[0] is None
    assert scan(values,history=rows,version=2)[0] is None
    # Equality with the lower swing or a sweep only on the second candle fails.
    assert scan([(1060,1065,low,low),values[1]],history=rows)[0] is None
    assert scan([(1060,1065,1059,1061),(1060,1065,890,1062)],history=rows)[0] is None
    rows[-1].close=990
    rows[-1].low=989
    assert scan(values,history=rows)[0] is None


@pytest.mark.parametrize('mode',['paper','live'])
@pytest.mark.parametrize('size',['risk','manual'])
@pytest.mark.parametrize('confirmation_low',[24960,24982])
def test_replay_and_mock_orders_use_first_green_minute(mode,size,confirmation_low,tmp_path):
    d,s=second_gap_setup(False)
    p,rows,_=falling_highs()
    for bar in [p,*rows]:
        for key in ('open','close','high','low'):
            setattr(bar,key,getattr(bar,key)+23960)
    d.daily[-1]=p
    d.daily[0].timestamp=p.timestamp-timedelta(days=1)
    # The 09:15 spot low is 24970. Both a higher and a lower green candle
    # must use the 09:16 option low, not the lowest spot minute.
    d.spot[1].low=confirmation_low
    s.entry_setups=[KEY]
    s.sizing_mode=size
    trade,=run(d,s,prior_loader=lambda _:rows)['sessions'][0]['trades']
    assert trade['entry_time'].endswith('09:17:01+05:30')
    assert trade['swing_time']==d.spot[1].timestamp.isoformat()
    assert trade['swing_source']=='opening_two_low_sweep'
    assert trade['stop_reference']=='first_green_confirmation'
    assert trade['sizing_stop']==140
    assert trade['initial_stop']==trade['sizing_stop']==140
    ex,r,b,clock=env(tmp_path,mode,'bullish')
    r['settings']=s.model_dump(mode='json')
    r.pop('manual_signal_time',None)
    clock[0]=d.spot[-1].timestamp+timedelta(seconds=1)
    market=ex.market_factory(b,[],OPEN.date(),ex.clock)
    market.context=lambda now:dict(nifty=d.spot,nifty_daily=d.daily,previous_nifty=p,previous_nifty_minutes=rows)
    ex.markets[r['id']]=market
    cache=ex.buy_minutes=BuyMinutes(b,dict(security_id='900'),OPEN.date())
    cache.poll=lambda now:({}, {v.timestamp:v for v in d.options[:-1]}, '')
    ex.step(r)
    assert r['current']['sizing_stop']==trade['sizing_stop']
    assert r['current']['swing_time']==trade['swing_time']
    assert len(b.sent)==(1 if mode=='live' else 0)
    d.options.pop(1)
    assert run(d,s,prior_loader=lambda _:rows)['metrics']['incomplete']==1


@pytest.mark.parametrize('mode',['paper','live'])
@pytest.mark.parametrize('touch_previous_low',[False,True])
def test_first_green_sweep_takes_priority_over_other_opening_rules(mode,touch_previous_low,tmp_path):
    d,s=second_gap_setup(False)
    p,rows=prior()
    for bar in [p,*rows]:
        for key in ('open','close','high','low'):
            setattr(bar,key,getattr(bar,key)+24060)
    d.daily[-1]=p
    d.daily[0].timestamp=p.timestamp-timedelta(days=1)
    s.entry_setups=[KEY]
    s.swing_buffer=2.5
    first=d.spot[0]
    first.open,first.close=24999,25000
    if touch_previous_low:first.low=p.low
    d.options[0].low=138
    d.options[1].low=105
    trade,=run(d,s,prior_loader=lambda _:rows)['sessions'][0]['trades']
    audit=trade['nifty_confirmation']
    assert audit['activation_reason']=='first_minute_sweeps_latest_two_prior_lows'
    assert audit['also_qualified']==('previous_day_low_touch' if touch_previous_low else 'gap_down_at_least_100_points')
    assert len(audit['swept_swing_lows'])==2
    assert trade['entry_time'].endswith('09:16:01+05:30')
    assert trade['swing_time']==first.timestamp.isoformat()
    assert trade['sizing_stop']==trade['initial_stop']==135.5
    assert trade['risk_per_lot']==145
    ex,r,b,clock=env(tmp_path,mode,'bullish')
    r['settings']=s.model_dump(mode='json')
    r.pop('manual_signal_time',None)
    market=ex.market_factory(b,[],OPEN.date(),ex.clock)
    market.context=lambda now:dict(nifty=d.spot,nifty_daily=d.daily,previous_nifty=p,previous_nifty_minutes=rows)
    ex.markets[r['id']]=market
    cache=ex.buy_minutes=BuyMinutes(b,dict(security_id='900'),OPEN.date())
    cache.poll=lambda now:({}, {OPEN:d.options[0]}, '')
    clock[0]=OPEN+MINUTE
    ex.step(r)
    assert not r['current'] and not b.sent
    clock[0]+=timedelta(seconds=1)
    ex.step(r)
    assert r['current']['initial_stop']==r['current']['sizing_stop']==135.5
    assert r['current']['swing_time']==trade['swing_time']
    assert len(b.sent)==(1 if mode=='live' else 0)
    d.options.pop(0)
    result=run(d,s,prior_loader=lambda _:rows)['sessions'][0]
    assert result['status']=='incomplete' and '09:15' in result['reason']
