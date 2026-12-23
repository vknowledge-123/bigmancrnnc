from datetime import timedelta

import pytest

from app.models import Bar, Dataset, OptionBar
from app.nifty_buy_backtest import run
from app.nifty_buy_minutes import BuyMinutes
from app.nifty_buy_risk import MINUTE
from test_nifty_buy import env, settings
from test_nifty_buy_trailing import OPEN


def setup(bear):
    # Retest 09:21, extreme 09:22, confirmation 09:23, entry 09:24.
    # The entry minute makes a still larger extreme and must never affect sizing.
    prices=[(0,20,-20,0)]*3+[(0,2,-27,-19),(-19,-10,-20,-11),(-11,2,-12,0),
                           (0,1,-30,-23),(-23,-17,-35,-25),(-25,2,-26,0),(0,160,-50,130)]
    bars=[]
    options=[]
    for i,(o,h,l,c) in enumerate(prices):
        if bear:o,h,l,c=-o,-l,-h,-c
        stamp=OPEN+i*MINUTE
        bars.append(Bar(timestamp=stamp,open=25000+o,high=25000+h,low=25000+l,close=25000+c))
        options.append(OptionBar(timestamp=stamp,expiry=stamp.date(),lot_size=10,
            strike=25100 if bear else 24900,option_type='PE' if bear else 'CE',
            open=150,high=170,low=142 if i==7 else 130,close=155))
    daily=[Bar(timestamp=OPEN-timedelta(days=i),open=25000,close=24950 if bear else 25050,
               low=24900,high=25100) for i in (2,1)]
    s=settings(backtest_direction='auto',sizing_mode='risk',stop_mode='swing_premium')
    s.entry_setups=['sweep_bearish' if bear else 'sweep_bullish']
    return Dataset(name='Sweep',daily=daily,spot=bars,options=options),s


@pytest.mark.parametrize('bear',[False,True])
@pytest.mark.parametrize('size',['risk','manual'])
def test_setup_extreme_before_entry(bear,size):
    d,s=setup(bear)
    s.sizing_mode=size
    trade,=run(d,s)['sessions'][0]['trades']
    assert trade['entry_time'].endswith('09:24:01+05:30')
    assert trade['swing_source']=='setup_sweep'
    assert trade['swing_time']==d.spot[7].timestamp.isoformat()
    assert trade['swing_known_at']==d.spot[9].timestamp.isoformat()
    assert trade['swing_level']==(25035 if bear else 24965)
    assert trade['sizing_stop']==140 and trade['risk_per_lot']==100
    assert trade['initial_stop']==trade['sizing_stop']==140
    d.options.pop(7)
    result=run(d,s)['sessions'][0]
    assert result['status']=='incomplete' and '09:22' in result['reason']


@pytest.mark.parametrize('idx',[6,8])
def test_both_endpoints_and_latest_tie(idx):
    d,s=setup(False)
    d.spot[idx].low=24965 if idx==8 else 24960
    trade,=run(d,s)['sessions'][0]['trades']
    assert trade['swing_time']==d.spot[idx].timestamp.isoformat()
    assert trade['initial_stop']==128


def gap_setup(bear):
    # 09:15 range 24970-25010, retracement zone 24986-24990. The 09:17
    # reversal touches a deeper extreme before a 2-right pivot could exist.
    d,s=setup(bear)
    d.spot=d.spot[:4]
    d.options=d.options[:4]
    levels=[(-25,10,-30,8),(8,9,-12,-10),(-10,4,-18,0),(0,160,-50,130)]
    for i,(o,h,l,c) in enumerate(levels):
        if bear:o,h,l,c=-o,-l,-h,-c
        d.spot[i]=Bar(timestamp=OPEN+i*MINUTE,open=25000+o,high=25000+h,low=25000+l,close=25000+c)
        d.options[i].low=[110,128,142,115][i]
    if bear:
        # PE uses a red close below the green low and the highest spot
        # minute up to confirmation, irrespective of retracement.
        d.spot[0]=Bar(timestamp=OPEN,open=25015,high=25017,low=25001,close=25002)
        d.spot[1]=Bar(timestamp=OPEN+MINUTE,open=25002,high=25012,low=25001,close=25010)
    for bar in d.daily:
        bar.open=25100 if bear else 24900
        bar.low,bar.high=(25040,25150) if bear else (24850,24960)
    s.entry_setups=['gap_retracement_bearish' if bear else 'gap_retracement_bullish']
    return d,s


@pytest.mark.parametrize('bear',[True,False])
def test_gap_sizing_uses_confirmation_minute_not_cheapest_option_or_future(bear):
    d,s=gap_setup(bear)
    trade,=run(d,s)['sessions'][0]['trades']
    assert trade['swing_source']==('session_high' if bear else 'gap_retracement')
    assert trade['entry_time'].endswith('09:18:01+05:30')
    assert trade['swing_time']==d.spot[2].timestamp.isoformat()
    assert trade['swing_level']==(25018 if bear else 24982)
    assert trade['sizing_stop']==trade['initial_stop']==140
    d.options.pop(2)
    assert run(d,s)['metrics']['incomplete']==1


def test_gap_reference_keeps_first_zone_touch_across_repeat_touches():
    d,s=gap_setup(False)
    d.spot[1].low=24979
    d.spot.insert(2,Bar(timestamp=OPEN+2*MINUTE,open=24991,high=24993,low=24986,close=24989))
    d.options.insert(2,d.options[1].model_copy(update={'low':125}))
    for i in (2,3,4):
        d.options[i].timestamp=d.spot[i].timestamp=OPEN+i*MINUTE
    trade,=run(d,s)['sessions'][0]['trades']
    assert trade['swing_time']==d.spot[1].timestamp.isoformat()
    assert trade['initial_stop']==126


def second_gap_setup(bear):
    d,s=gap_setup(bear)
    s.entry_setups=['gap_second_bearish' if bear else 'gap_second_bullish']
    # First candle is opposite, second candle overlaps the zone and confirms.
    d.spot[0].open,d.spot[0].close=d.spot[0].close,d.spot[0].open
    d.spot.pop(1)
    d.options.pop(1)
    for i in (1,2):
        d.spot[i].timestamp=d.options[i].timestamp=OPEN+i*MINUTE
    return d,s


@pytest.mark.parametrize('bear',[False,True])
def test_second_gap_retest_sizing_and_limits(bear):
    d,s=second_gap_setup(bear)
    trade,=run(d,s)['sessions'][0]['trades']
    assert trade['entry_time'].endswith('09:17:01+05:30')
    assert trade['swing_time']==d.spot[1].timestamp.isoformat()
    assert trade['swing_source']==('session_high' if bear else 'gap_second_retracement')
    assert trade['sizing_stop']==140 and trade['risk_per_lot']==100
    assert trade['initial_stop']==trade['sizing_stop']==140
    if bear:assert not trade['nifty_confirmation']['retracement_required']
    else:assert trade['nifty_confirmation']['retest_candle']==trade['nifty_confirmation']['confirmation_candle']
    d.options[1].lot_size=d.options[2].lot_size=65
    d.options[1].low=90
    assert 'above the per-trade budget' in run(d,s)['sessions'][0]['reason']
    d.options.pop(1)
    assert run(d,s)['metrics']['incomplete']==1


@pytest.mark.parametrize('bear',[False,True])
def test_second_gap_without_retest_has_no_sizing_exception(bear):
    d,s=second_gap_setup(bear)
    if bear:d.spot[1].high=25010
    else:d.spot[1].low=24991
    result=run(d,s)['sessions'][0]
    if bear:
        assert result['trades'][0]['swing_time']==OPEN.isoformat()
    else:
        assert result['status']=='skipped' and 'No confirmed Nifty swing' in result['reason']


@pytest.mark.parametrize('pattern',[setup,gap_setup,second_gap_setup])
@pytest.mark.parametrize('mode',['live','paper'])
@pytest.mark.parametrize('bear',[False,True])
def test_mock_order_matches_replay(bear,mode,tmp_path,pattern):
    d,s=pattern(bear)
    trade,=run(d,s)['sessions'][0]['trades']
    ex,r,b,clock=env(tmp_path,mode,'bearish' if bear else 'bullish')
    r['settings']=s.model_dump(mode='json')
    r.pop('manual_signal_time',None)
    clock[0]=d.spot[-1].timestamp+timedelta(seconds=1)
    market=ex.market_factory(b,[],OPEN.date(),ex.clock)
    market.context=lambda now:dict(nifty=d.spot,nifty_daily=d.daily,previous_nifty=d.daily[-1])
    ex.markets[r['id']]=market
    cache=ex.buy_minutes=BuyMinutes(b,dict(security_id='900'),OPEN.date())
    cache.poll=lambda now:({}, {v.timestamp:v for v in d.options[:-1]}, '')
    ex.step(r)
    assert r['current']['initial_stop']==trade['initial_stop']==140
    assert r['current']['swing_time']==trade['swing_time']
    assert len(b.sent)==(1 if mode=='live' else 0)
