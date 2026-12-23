from datetime import timedelta

import pytest

from app.daily_report import daily_csv
from app.models import Bar, OptionBar
from app.nifty_buy_backtest import run
from app.nifty_buy_minutes import BuyMinutes
from app.nifty_buy_risk import initial_plan
from test_nifty_buy import START, env, history, settings


def minute(i):
    return START+timedelta(minutes=i)


def entry(i):
    return minute(i)+timedelta(seconds=1)


def scenario(direction='bullish',signals=(3,5),valid=5):
    """Stop at minute 1. Each signal needs two new candles, known at minute i."""
    s=settings(backtest_direction=direction,live_direction=direction)
    s.max_trades=2
    data=history()
    data.spot=[]
    data.options=[]
    bull=direction=='bullish'
    side=1 if bull else -1
    for i in range(-1,62):
        move=-side if i+2 in signals else 4*side if i+1 in signals else 0
        high,low=25005,24995
        if i+2 in signals:high,low=25002,24998
        if i==valid:
            if bull:high=25150
            else:low=24850
        data.spot.append(Bar(timestamp=minute(i),open=25000,high=high,low=low,close=25000+move))
        premium=20 if i in signals and i!=valid else 150
        # The initial close is exactly 25,000. The reversal closes at 25,004
        # or 24,996 and selects the 25,000 contract for the second trade.
        strike=25000 if i>=1 else (24900 if bull else 25100)
        data.options.append(OptionBar(timestamp=minute(i),open=premium,high=premium+10,
            low=119 if i==0 else premium-5,close=premium,expiry=START.date(),
            strike=strike,option_type='CE' if bull else 'PE',lot_size=10))
    return data,s


@pytest.mark.parametrize('direction',['bullish','bearish'])
def test_rejected_signals_keep_slot_and_require_new_opposite(direction):
    data,s=scenario(direction,(3,5,8),8)
    # A continuation candle after the second rejection cannot reuse its opposite.
    data.spot[6].close=data.spot[5].close
    day=run(data,s)['sessions'][0]
    assert [t['reason'] for t in day['trades']]==['stop','target']
    assert day['trades'][1]['entry_time']==entry(8).isoformat()
    assert day['trades'][1]['nifty_confirmation']['opposite']['timestamp']==minute(6).isoformat()
    assert [x['signal_time'] for x in day['reentry_rejections']]==[minute(i).isoformat() for i in (3,5)]
    assert all(x['reentry_deadline']==entry(60).isoformat() for x in day['reentry_rejections'])
    assert day['pnl']==-300 and day['reason']=='target'
    csv=daily_csv([day],include_lot_size=True).body.decode()
    assert all(minute(i).isoformat() in csv for i in (3,5))


@pytest.mark.parametrize('last',[60,61])
def test_original_deadline_includes_exact_entry_second_only(last):
    data,s=scenario(signals=(3,last),valid=last)
    day=run(data,s)['sessions'][0]
    assert day['status']=='complete' and len(day['reentry_rejections'])==1
    if last==60:
        assert day['trades'][1]['entry_time']==entry(60).isoformat()
    else:
        assert len(day['trades'])==1 and day['reason']=='stop'


def test_retry_validates_budget_and_missing_data_still_blocks_replay():
    data,s=scenario()
    data.options[4]=data.options[4].model_copy(update=dict(open=3000,high=3000))
    day=run(data,s)['sessions'][0]
    assert 'budget' in day['reentry_rejections'][0]['reason']
    assert len(day['trades'])==2
    data.options.pop(6)
    day=run(data,s,allow_entry_delay=True)['sessions'][0]
    assert day['status']=='incomplete' and 'Missing exact' in day['reason']


def add_initial_swing(data,s):
    s.stop_mode='swing_premium'
    for i in range(-10,-1):
        data.spot.append(Bar(timestamp=minute(i),open=25000,high=25020 if i==-4 else 25005,
                             low=24980 if i==-4 else 24995,close=25000))
    data.options.append(data.options[0].model_copy(update=dict(timestamp=minute(-4),low=140)))


def test_rejected_signal_does_not_supply_the_next_stop():
    data,s=scenario()
    add_initial_swing(data,s)
    data.spot[3].low=24970
    data.options[3].low=142
    data.options[4]=data.options[4].model_copy(update=dict(open=137,high=140,low=130,close=137))
    data.options[5].low=135
    day=run(data,s)['sessions'][0]
    assert len(day['reentry_rejections'])==1
    assert [t['initial_stop'] for t in day['trades']]==[138,133]
    assert day['trades'][1]['swing_time']==minute(4).isoformat()


@pytest.mark.parametrize('direction',['bullish','bearish'])
@pytest.mark.parametrize('mode',['paper','live'])
def test_spot_reversal_reentry_at_094801_uses_0946_option_low(tmp_path,direction,mode):
    data,s=scenario(direction,(23,),23)
    add_initial_swing(data,s)
    bull=direction=='bullish'
    # 09:45 sets the opposite level. 09:46 turns but only 09:47 breaks it.
    sign=1 if bull else -1
    data.spot[21].close=25000-sign
    data.spot[21].high,data.spot[21].low=25002,24998
    data.spot[22].close=25000+sign
    if bull:
        data.spot[22].low=24990
        data.spot[24].low=24900
    else:
        data.spot[22].high=25010
        data.spot[24].high=25100
    data.options[21].low=110  # Lower premium, but not the spot extreme
    data.options[22].low=135
    first,retry=run(data,s)['sessions'][0]['trades']
    ex,r,b,clock=env(tmp_path,mode,direction,signal_close=data.spot[23].close)
    r.update(settings=s.model_dump(mode='json'),trades=[first])
    market=ex.market_factory(b,[],START.date(),ex.clock)
    market.context=lambda now:dict(nifty=data.spot,nifty_daily=data.daily)
    ex.markets[r['id']]=market
    cache=ex.buy_minutes=BuyMinutes(b,dict(security_id='900'),START.date())
    cache.poll=lambda now:({}, {x.timestamp:x for x in data.options if x.timestamp<minute(23)}, '')
    clock[0]=minute(23)
    ex.step(r)
    assert not r['current'] and not b.sent
    clock[0]=entry(23)
    ex.step(r)
    for trade in (retry,r['current']):
        assert trade['strike']==25000
        assert trade['entry_time'].endswith('09:48:01+05:30')
        assert trade['swing_source']=='spot_reversal'
        assert trade['swing_time']==minute(21).isoformat()
        assert trade['swing_known_at']==minute(23).isoformat()
        assert trade['swing_option_low']==135
        assert trade['initial_stop']==trade['sizing_stop']==133
    assert len(b.sent)==(1 if mode=='live' else 0)
    data.options.pop(22)
    day=run(data,s)['sessions'][0]
    assert day['status']=='incomplete' and '09:46' in day['reason']


@pytest.mark.parametrize('direction',[1,-1])
def test_round_reversal_uses_sweep_even_before_opposite_candle(direction):
    data,s=scenario()
    s.stop_mode='swing_premium'
    spot={x.timestamp:x for x in data.spot}
    if direction==1:spot[minute(0)].low=24980
    else:spot[minute(0)].high=25020
    audit=dict(round_entry=True,entry_setup='sweep_bullish' if direction==1 else 'sweep_bearish',
               sweep_candle=minute(0).isoformat(),opposite_candle=minute(1).isoformat())
    options={x.timestamp:x for x in data.options}
    plan=initial_plan(25000,150,direction,s,minute(3),spot,options.get,audit)
    assert plan['swing_source']=='round_sweep' and plan['swing_time']==minute(0).isoformat()
    assert plan['initial_stop']==117


@pytest.mark.parametrize('mode',['paper','live'])
@pytest.mark.parametrize('direction',['bullish','bearish'])
def test_executor_waits_after_rejection_then_enters_once(tmp_path,mode,direction):
    data,s=scenario(direction)
    ex,r,b,clock=env(tmp_path,mode,direction,signal_close=data.spot[3].close)
    r['settings']=s.model_dump(mode='json')
    r['trades']=[dict(entry_time=entry(0).isoformat(),exit_time=minute(1).isoformat(),
                      reason='stop',bias=direction)]
    market=ex.market_factory(b,[],START.date(),ex.clock)
    market.context=lambda now:dict(nifty=data.spot,nifty_daily=data.daily)
    ex.markets[r['id']]=market
    clock[0]=entry(3)
    b.premium=20
    ex.step(r)
    assert r['status']=='watching' and not r['current'] and not b.sent
    assert r['reentry_scan_start']==minute(3).isoformat() and 'setup' not in r
    r=ex.store.get('stock_session',r['id'])
    b.premium=150
    ex.step(r)
    assert len(r['reentry_rejections'])==1 and not r['current'] and not b.sent
    clock[0]=entry(5)
    ex.step(r)
    assert r['current']['reentry'] and r['current']['entry_time']==entry(5).isoformat()
    assert len(b.sent)==(1 if mode=='live' else 0)
