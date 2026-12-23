from datetime import timedelta
import json

import httpx
import pytest

from app.dhan import Dhan
from app.models import Bar, Dataset, OptionBar
from app.nifty_buy_backtest import run
from app.nifty_buy_minutes import BuyMinutes
from app.nifty_buy_risk import (MINUTE, activate, check_reversal,
                               latest_swing, InvalidStop, sync_fill_stop, three_minute)
from app.price_action import MissingPatternData
from test_nifty_buy import env, settings, START

OPEN=START.replace(minute=15)


def example(bear=False):
    # Green 09:21, two reds, only the latter breaks the green low.
    prices=[(0,0)]*6+[(0,40),(40,60),(60,55),(55,50),(50,45),(45,35),
                        (35,20),(20,10),(10,-5)]
    spot=[]
    options=[]
    sign=-1 if bear else 1
    for i,(a,z) in enumerate(prices):
        stamp=OPEN+i*MINUTE
        op=25000+sign*a
        close=25000+sign*z
        spot.append(Bar(timestamp=stamp,open=op,close=close,high=max(op,close),low=min(op,close)))
        options.append(OptionBar(timestamp=stamp,open=150 if i<=6 else 170,high=190,low=143 if i<=6 else 162,
                                 close=170,expiry=stamp.date(),strike=25100 if bear else 24900,
                                 option_type='PE' if bear else 'CE',lot_size=10))
    return Dataset(name='Reversal',spot=spot,options=options,daily=[spot[0].model_copy(update={'timestamp':OPEN-timedelta(days=3)})])


def config(bear=False,**kw):
    return settings(backtest_direction='bearish' if bear else 'bullish',backtest_entry_time='09:21',**kw)


@pytest.mark.parametrize('bear',[False,True])
def test_three_minute_exit_preserves_last_opposite_after_intervening_red_or_green(bear):
    dataset=example(bear)
    t=run(dataset,config(bear))['sessions'][0]['trades'][0]
    assert t['reason']=='three_minute_reversal'
    assert t['cost_sl_activated_at']==OPEN.replace(minute=22).isoformat()
    assert t['trail_activated_at']==OPEN.replace(minute=23).isoformat()
    assert t['trail_reference']['timestamp']==OPEN.replace(minute=21).isoformat()
    assert t['exit_time']==OPEN.replace(minute=30).isoformat()
    assert t['stop']==t['entry']==150 and t['stop_basis']=='premium'
    assert t['pnl']==200


def test_missing_or_still_forming_candle_cannot_exit_or_shift_alignment():
    d=example()
    bars={b.timestamp:b for b in d.spot}
    trend=dict(exit_direction=1,trail_active=True,trail_activated_at=OPEN.replace(minute=23).isoformat())
    assert not check_reversal(trend,bars,OPEN.replace(minute=29,second=59))
    with pytest.raises(ValueError,match='boundary'):three_minute(bars,OPEN.replace(minute=22))
    del bars[OPEN.replace(minute=28)]
    with pytest.raises(MissingPatternData):check_reversal(trend,bars,OPEN.replace(minute=30))
    assert 'trail_exit_known' not in trend


@pytest.mark.parametrize('bear',[False,True])
def test_latest_confirmed_swing_uses_identical_contract_minute_and_buffer(bear):
    d=example(bear)
    if bear:d.spot[3].high=25018
    else:d.spot[3].low=24982
    d.options[3].low=132
    s=config(bear,stop_mode='swing_premium')
    t=run(d,s)['sessions'][0]['trades'][0]
    assert t['swing_option_low']==132 and t['initial_stop']==130
    assert t['swing_time']==d.spot[3].timestamp.isoformat()
    assert t['swing_known_at']==d.spot[6].timestamp.isoformat()
    assert t['initial_stop_basis']=='premium' and t['sizing_stop']==130
    d.options.pop(3)
    assert run(d,s)['metrics']['incomplete']==1


def test_unconfirmed_swing_and_invalid_buffer_cannot_open_position():
    d=example()
    d.spot[4].low=24975
    with pytest.raises(InvalidStop):latest_swing({x.timestamp:x for x in d.spot},OPEN+6*MINUTE,1)
    d.spot[4].low=25000
    d.spot[3].low=24980
    assert run(d,config(stop_mode='swing_premium',swing_buffer=500))['metrics']['skipped']==1


@pytest.mark.parametrize('gap',[True,False])
def test_cost_stop_gap_and_touch_use_premium_not_spot(gap):
    d=example()
    d.options[7].low=140
    if gap:d.options[7].open=145
    t=run(d,config())['sessions'][0]['trades'][0]
    assert t['reason']==('cost_sl_gap' if gap else 'cost_sl')
    assert t['exit']==(145 if gap else 150)
    assert t['exit_source']==('minute_open' if gap else 'premium_stop')
    assert not t['trail_active']


def test_fixed_premium_and_partial_fills_use_actual_average():
    d=example()
    d.options[6].low=120
    s=config(stop_mode='premium')
    t=run(d,s)['sessions'][0]['trades'][0]
    assert t['reason']=='stop' and t['exit']==120
    t.update(entry_qty=5,entry_value=800)
    sync_fill_stop(t,s)
    assert t['stop']==130
    activate(t,s,25040,START)
    assert t['stop']==160
    t.update(entry_qty=10,entry_value=1580)
    sync_fill_stop(t,s)
    assert t['stop']==158


@pytest.mark.parametrize('bear',[False,True])
def test_paper_thresholds_and_cost_stop_when_spot_unavailable(tmp_path,bear):
    ex,r,b,at=env(tmp_path,direction='bearish' if bear else 'bullish')
    at[0]+=timedelta(seconds=1)
    ex.step(r)
    t=r['current']
    b.premium=180
    for points in (39.99,40,59.99,60):
        b.nifty=25000+(-points if bear else points)
        ex.step(r)
        assert t['cost_sl_active']==(points>=40)
        assert t['trail_active']==(points>=60)
    assert t['stop']==150.01
    original=b.quotes
    b.premium=149
    b.quotes=lambda ids:{'900':original(ids)['900']}
    ex.step(r)
    assert not r['current'] and not b.sent and r['trades'][0]['reason']=='cost_sl'


def test_minute_cache_exact_contract_once_per_completed_minute(tmp_path):
    calls=[]
    def transport(req):
        body=json.loads(req.content)
        calls.append(body)
        stamps=[OPEN,OPEN+MINUTE]
        return httpx.Response(200,json=dict(open=[1,1],high=[2,2],low=[1,1],close=[2,2],
                   timestamp=[x.timestamp() for x in stamps]))
    b=Dhan(dict(client_id='test',access_token='fake'),tmp_path,httpx.MockTransport(transport))
    cache=BuyMinutes(b,dict(security_id='900'),OPEN.date())
    now=OPEN+MINUTE
    try:
        cache.refresh(now)
        cache.refresh(now+timedelta(seconds=30))
        assert len(calls)==2 and set(cache.spot)==set(cache.option)=={OPEN}
        assert [x['securityId'] for x in calls]==['13','900']
        assert calls[1]['instrument']=='OPTIDX'
        assert all(x['interval']=='1' and x['fromDate'].endswith('09:14:00') for x in calls)
    finally:b.http.close()


def test_paper_swing_entry_and_three_minute_exit(tmp_path):
    ex,r,b,at=env(tmp_path)
    d=example()
    # Recreate the signal at 09:21 and feed only known candles to the monitor.
    at[0]=OPEN.replace(minute=21,second=1)
    r['manual_signal_time']=at[0].replace(second=0).isoformat()
    r['settings']['stop_mode']='swing_premium'
    d.spot[3].low=24980
    d.options[3].low=130
    market=ex.market_factory(b,[],OPEN.date(),ex.clock)
    market.context=lambda now:dict(nifty=d.spot,nifty_daily=d.daily)
    ex.markets[r['id']]=market
    cache=ex.buy_minutes=BuyMinutes(b,dict(security_id='900'),OPEN.date())
    def poll(now):
        return ({x.timestamp:x for x in d.spot if x.timestamp+MINUTE<=now},
                {x.timestamp:x for x in d.options if x.timestamp+MINUTE<=now},'')
    cache.poll=poll
    ex.step(r)
    assert r['current']['stop']==128
    b.nifty=25060
    b.premium=180
    at[0]=OPEN.replace(minute=22,second=10)
    ex.step(r)
    assert r['current']['trail_active']
    at[0]=OPEN.replace(minute=29,second=59)
    ex.step(r)
    assert r['current']
    at[0]=OPEN.replace(minute=30)
    ex.step(r)
    assert r['trades'][0]['reason']=='three_minute_reversal' and not b.sent


def test_live_stop_uses_reconciled_fill_and_one_exit(tmp_path):
    ex,r,b,at=env(tmp_path,'live','bearish')
    at[0]+=timedelta(seconds=2)
    ex.step(r)
    b.net=10
    b.book[0]['orderStatus']='TRADED'
    b.tradebook=[dict(orderId='1',exchangeTradeId='a',securityId='900',exchangeSegment='NSE_FNO',
                      productType='INTRADAY',transactionType='BUY',tradedQuantity=10,tradedPrice=149.95)]
    b.nifty=24960
    b.premium=174
    ex.step(r)
    assert r['current']['stop']==149.95
    b.premium=149.95
    ex.step(r)
    ex.step(r)
    assert r['current']['exit_reason']=='cost_sl' and len(b.sent)==2
    assert b.sent[-1]['quantity']==10


def test_missed_premium_touch_after_entry_is_caught_by_live_minute_monitor(tmp_path):
    ex,r,b,at=env(tmp_path)
    r['settings'].update(stop_mode='premium',stop_points=15)
    at[0]+=timedelta(seconds=1)
    ex.step(r)
    cache=ex.buy_minutes=BuyMinutes(b,dict(security_id='900'),OPEN.date())
    stamp=START+MINUTE
    bar=Bar(timestamp=stamp,open=25000,high=25001,low=24999,close=25000)
    opt=Bar(timestamp=stamp,open=149,high=160,low=130,close=153)
    cache.poll=lambda now:({stamp:bar},{stamp:opt},'')
    at[0]=stamp+MINUTE
    b.premium=151
    ex.step(r)
    assert r['trades'][0]['exit_candle']==stamp.isoformat()
    assert r['trades'][0]['exit']==151 and r['trades'][0]['reason']=='stop'
