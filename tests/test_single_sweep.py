"""Mirrored after-09:45 rules, using only completed Nifty minutes."""
from datetime import timedelta

import pytest

from app.models import Bar, Dataset, OptionBar
from app.nifty_bias import first_entry, replay_entry
from app.price_action import shortcut_rejection
from app.nifty_buy import signal_for
from app.nifty_buy_backtest import run
from app.nifty_buy_minutes import BuyMinutes
from app.nifty_buy_risk import MINUTE
from app.stock_models import stock_defaults
from test_nifty_buy import env, settings
from test_nifty_buy_trailing import OPEN

DAY=OPEN.date()


def sample(bear, sweep=30, confirm=31):
    rows=[(0,20,-2,5),(5,10,-20,-3)]+[(0,1,-1,0)]*31
    rows[sweep]=(1,27,1,10)
    rows[confirm]=(10,11,-2,0)
    rows[32]=(0,50,-160,-130)
    spot=[]; options=[]
    for i,(o,h,l,c) in enumerate(rows):
        if not bear:o,h,l,c=-o,-l,-h,-c
        stamp=OPEN+i*MINUTE
        spot.append(Bar(timestamp=stamp,open=25000+o,high=25000+h,low=25000+l,close=25000+c))
        options.append(OptionBar(timestamp=stamp,expiry=DAY,lot_size=10,strike=25100 if bear else 24900,
            option_type='PE' if bear else 'CE',open=150,high=210,low=142 if i==sweep else 130,close=170))
    daily=[Bar(timestamp=OPEN-timedelta(days=d),open=25000,high=25015,low=24985,
               close=24990 if bear else 25010) for d in (2,1)]
    s=settings(backtest_direction='auto',sizing_mode='risk',stop_mode='swing_premium')
    s.entry_setups=['sweep_bearish' if bear else 'sweep_bullish']
    return Dataset(name='Single sweep',spot=spot,daily=daily,options=options),s


def outside_sample(bear,sweep=30,confirm=31):
    d,s=sample(bear,sweep,confirm)
    # Opening level is 25020 (short) or 24980 (long). Even after the
    # opposite-candle breakout, the signal and entry are still outside it.
    def set_bar(i,o,h,l,c):
        if not bear:o,h,l,c=-o,-l,-h,-c
        d.spot[i]=Bar(timestamp=OPEN+i*MINUTE,open=25000+o,high=25000+h,low=25000+l,close=25000+c)
    set_bar(sweep,25,29,24,27)
    set_bar(confirm,27,28,19,22)
    set_bar(32,21,50,-160,-130)
    return d,s


@pytest.mark.parametrize('bear',[False,True])
@pytest.mark.parametrize('engine',['nifty50','stock_options','nifty_buy','stocks','options'])
@pytest.mark.parametrize('sweep,confirm',[(21,30),(30,31)])
def test_closed_minute_gate_and_mirrored_sweeps(bear,engine,sweep,confirm):
    d,s=outside_sample(bear,sweep,confirm)
    when=OPEN+(confirm+1)*MINUTE
    base=s if engine=='nifty_buy' else stock_defaults(engine if engine!='options' else 'stocks')
    def scan(now):
        return first_entry(d.spot,d.daily,DAY,base.nifty,asof=now,round_entry=base.use_index_rules(),
                           allowed_setups=None if engine=='options' else s.entry_setups)
    assert scan(when-timedelta(seconds=1))[0] is None
    t,a=scan(when)
    assert t==when and a['single_sweep_entry'] and a['bias']==('bearish' if bear else 'bullish')
    assert a['sweep_candle']==d.spot[sweep].timestamp.isoformat()
    assert a['entry_not_before']==(when+timedelta(seconds=1)).isoformat()
    assert scan(when+MINUTE)[0]==when
    d.spot[confirm].close=a['confirmation_level']
    assert scan(when)[0] is None


@pytest.mark.parametrize('bear',[True,False])
@pytest.mark.parametrize('distance',[0,-.05,.05])
def test_0945_close_strictly_outside_original_range(bear,distance):
    d,s=outside_sample(bear,21,30)
    sign=1 if bear else -1
    d.spot[30].close=25000+sign*(20+distance)
    known,a=signal_for(d.spot,d.daily,DAY,s,[],OPEN+31*MINUTE)
    if distance<=0:
        assert known is None
        rejected=a['directions']['bearish' if bear else 'bullish']['last_rejected_reversal']
        assert rejected['opening_level']==25000+sign*20
        assert rejected['close']==d.spot[30].close
    else:
        assert known==OPEN+31*MINUTE and a['single_sweep_entry']


@pytest.mark.parametrize('bear',[True,False])
def test_fresh_reversal_needed_after_inside_breakout(bear):
    d,s=outside_sample(bear,21,30)
    sign=1 if bear else -1
    d.spot[30].close=25000+sign*20
    d.spot[31]=d.spot[30].model_copy(update=dict(timestamp=OPEN+31*MINUTE,close=25000+sign*22))
    assert signal_for(d.spot,d.daily,DAY,s,[],OPEN+32*MINUTE)[0] is None
    d.spot[31]=d.spot[21].model_copy(update=dict(timestamp=OPEN+31*MINUTE))
    d.spot[32]=d.spot[30].model_copy(update=dict(timestamp=OPEN+32*MINUTE,close=25000+sign*22))
    known,a=signal_for(d.spot,d.daily,DAY,s,[],OPEN+33*MINUTE)
    assert known==OPEN+33*MINUTE and a['opposite_candle']==d.spot[31].timestamp.isoformat()


def test_example_opening_low_and_exempt_full_pattern():
    audit=dict(single_sweep_entry=True,bias='bullish',opening_range_low=25250)
    assert shortcut_rejection(audit,25249.95) is None
    assert shortcut_rejection(audit,25250)
    assert shortcut_rejection(audit,25251)
    assert shortcut_rejection(dict(audit,single_sweep_entry=False),25251) is None


@pytest.mark.parametrize('bear',[True,False])
@pytest.mark.parametrize('mode',['paper','live'])
def test_entry_recross_blocks_even_after_valid_signal(tmp_path,bear,mode):
    d,s=outside_sample(bear)
    s.nifty.exit_time='09:48'
    d.spot[32].open=25020 if bear else 24980
    day=run(d,s)['sessions'][0]
    assert not day['trades'] and day['status']=='skipped'
    assert 'Nifty entry spot' in day['reason']
    assert replay_entry(d.spot,d.daily,DAY,s.nifty)[0] is None
    ex,r,b,clock=env(tmp_path,mode,'bearish' if bear else 'bullish')
    r['settings']=s.model_dump(mode='json')
    r.pop('manual_signal_time',None)
    market=ex.market_factory(b,[],DAY,ex.clock)
    market.context=lambda now:dict(nifty=d.spot,nifty_daily=d.daily,previous_nifty=d.daily[-1])
    ex.markets[r['id']]=market
    master=b.master()
    b.master=lambda:[dict(c,strike=d.options[0].strike) for c in master]
    b.nifty=d.spot[32].open
    cache=ex.buy_minutes=BuyMinutes(b,dict(security_id='900'),DAY)
    cache.poll=lambda now:({}, {v.timestamp:v for v in d.options[:-1]}, '')
    clock[0]=OPEN+32*MINUTE+timedelta(seconds=1)
    ex.step(r)
    assert r['status']=='watching' and not b.sent and not r['current']
    assert 'Nifty entry spot' in r['attempts'][-1]['reason']


@pytest.mark.parametrize('bear',[True,False])
def test_pre_cutoff_reversal_cannot_be_replayed_or_counted_as_a_new_break(bear):
    d,s=sample(bear,20,29)
    for i in (30,31):
        d.spot[i]=d.spot[29].model_copy(update={'timestamp':OPEN+i*MINUTE})
    def scan():return signal_for(d.spot,d.daily,DAY,s,[],OPEN+32*MINUTE)[0]
    assert scan() is None
    d.spot[30]=d.spot[20].model_copy(update={'timestamp':OPEN+30*MINUTE})
    # A touch of the virtual swing isn't a second liquidity sweep.
    assert scan() is None
    if bear:d.spot[30].high+=.05
    else:d.spot[30].low-=.05
    assert scan()==OPEN+32*MINUTE
    s.entry_setups=[]
    assert scan() is None


@pytest.mark.parametrize('bear',[False,True])
@pytest.mark.parametrize('engine',['nifty50','stock_options','nifty_buy','stocks','options'])
def test_morning_virtual_reversal_survives_0945_and_late_scan_cursor(bear,engine):
    d,s=sample(bear,6,15)
    base=s if engine=='nifty_buy' else stock_defaults(engine if engine!='options' else 'stocks')
    # The opposite candle at 09:29 and the 09:30 reversal both extend the
    # opening sweep. Only a later break of the 09:30 extreme can count.
    def candle(i,o,h,l,c):
        if not bear:o,h,l,c=-o,-l,-h,-c
        d.spot[i]=Bar(timestamp=OPEN+i*MINUTE,open=25000+o,high=25000+h,low=25000+l,close=25000+c)
    candle(14,10,30,8,24)
    candle(15,24,35,5,6)
    candle(29,5,31,3,16)
    candle(30,16,18,0,1)
    candle(31,1,35,0,14)
    candle(32,14,15,-2,-1)
    def scan(minutes,cursor=None):
        return first_entry(d.spot,d.daily,DAY,base.nifty,asof=OPEN+minutes*MINUTE,
                           scan_start=cursor,round_entry=base.use_index_rules(),
                           allowed_setups=None if engine=='options' else s.entry_setups)
    direction='bearish' if bear else 'bullish'
    for cursor in (None,OPEN+30*MINUTE):
        when,a=scan(33,cursor)
        assert when is None
        v=a['directions'][direction]['virtual_reversal']
        assert v['spot_level']==(25035 if bear else 24965)
        assert v['spot_time']==d.spot[15].timestamp.isoformat()
        assert v['confirmed_at']==d.spot[16].timestamp.isoformat()
        assert 'second_sweep' not in v
    candle(31,1,35.05,0,14)
    assert scan(32)[0] is None
    when,a=scan(33)
    assert when==OPEN+33*MINUTE and not a.get('single_sweep_entry')
    assert a['retest_level']==v['spot_level']
    assert a['virtual_reversal']['second_sweep']==d.spot[31].timestamp.isoformat()
    assert a['confirmation_candle']==d.spot[32].timestamp.isoformat()


@pytest.mark.parametrize('bear',[True,False])
@pytest.mark.parametrize('mode',['live','paper'])
def test_virtual_premium_is_informational_and_never_enters(tmp_path,bear,mode):
    d,s=sample(bear,6,15)
    # 09:30 sets the swing. A later premium stop touch cannot sweep spot.
    if bear:d.spot[15].high=25035
    else:d.spot[15].low=24965
    d.options[15].low=139
    d.spot[29]=d.spot[6].model_copy(update={'timestamp':OPEN+29*MINUTE})
    d.spot[30]=d.spot[15].model_copy(update={'timestamp':OPEN+30*MINUTE})
    d.spot=d.spot[:32]
    s.nifty.exit_time='09:47'
    day=run(d,s)['sessions'][0]
    assert day['status']=='skipped' and not day['trades']
    virtual,=day['signal']['virtual_reversals']
    assert virtual['premium']['low']==139 and virtual['premium']['stop']==137
    assert virtual['spot_time']==d.spot[15].timestamp.isoformat()
    ex,r,b,clock=env(tmp_path,mode,'bearish' if bear else 'bullish')
    r['settings']=s.model_dump(mode='json')
    r.pop('manual_signal_time',None)
    market=ex.market_factory(b,[],DAY,ex.clock)
    market.context=lambda now:dict(nifty=d.spot,nifty_daily=d.daily,previous_nifty=d.daily[-1])
    ex.markets[r['id']]=market
    reads=[]
    def history(day,contract,include_open):
        reads.append(contract['security_id'])
        return d.options
    b.option_history=history
    try:
        clock[0]=OPEN+16*MINUTE
        ex.step(r)
        future,=ex.virtual_quotes.values()
        assert future.result(timeout=2)['stop']==137
        clock[0]=OPEN+31*MINUTE+timedelta(seconds=1)
        ex.step(r)
        assert r['nifty_confirmation']['virtual_reversals']==[virtual]
        assert not b.sent and not r['current'] and not r['trades'] and reads==['900']
    finally:
        ex.shutdown()
    d.options.pop(15)
    day=run(d,s)['sessions'][0]
    assert day['status']=='skipped' and 'stop' not in day['signal']['virtual_reversals'][0]['premium']


@pytest.mark.parametrize('bear',[True,False])
def test_no_sweep_no_entry_or_unconfirmed_touch(bear):
    d,s=sample(bear)
    if bear:d.spot[30].high=25020
    else:d.spot[30].low=24980
    assert signal_for(d.spot,d.daily,DAY,s,[],OPEN+32*MINUTE)[0] is None


@pytest.mark.parametrize('mode',['paper','live'])
@pytest.mark.parametrize('bear',[True,False])
def test_exact_sweep_sizing_and_mock_orders_match_replay(tmp_path,mode,bear):
    d,s=outside_sample(bear)
    if bear:
        s.entry_setups.append('early_high_rejection')
        # The early PDH trade exceeds the budget. The later sweep fits.
        d.spot[0].open,d.spot[0].low,d.spot[1].close=25002,25001,25000
        s.risk_per_trade=200
    day=run(d,s)['sessions'][0]
    t,=day['trades']
    assert t['swing_time']==d.spot[30].timestamp.isoformat()
    assert t['initial_stop']==140 and t['swing_source']=='single_sweep'
    assert t['setup']==('single_sweep_bearish' if bear else 'single_sweep_bullish')
    ex,r,b,clock=env(tmp_path,mode,'bearish' if bear else 'bullish')
    b.nifty=d.spot[32].open
    master=b.master()
    b.master=lambda:[dict(c,strike=d.options[0].strike) for c in master]
    r['settings']=s.model_dump(mode='json')
    r.pop('manual_signal_time',None)
    market=ex.market_factory(b,[],DAY,ex.clock)
    market.context=lambda now:dict(nifty=d.spot,nifty_daily=d.daily,previous_nifty=d.daily[-1])
    ex.markets[r['id']]=market
    cache=ex.buy_minutes=BuyMinutes(b,dict(security_id='900'),DAY)
    cache.poll=lambda now:({}, {v.timestamp:v for v in d.options[:-1]}, '')
    clock[0]=OPEN+2*MINUTE+timedelta(seconds=1)
    ex.step(r)
    assert r['status']=='watching' and not b.sent
    if bear:
        for result in (day,r):
            rejected,=result['entry_rejections']
            assert rejected['setup']=='early_high_rejection' and 'budget' in rejected['reason']
    clock[0]=OPEN+32*MINUTE
    ex.step(r)
    assert not r['current'] and not b.sent
    clock[0]+=timedelta(seconds=1)
    ex.step(r)
    assert r['current']['initial_stop']==140 and r['current']['swing_time']==t['swing_time']
    assert len(b.sent)==(1 if mode=='live' else 0)
