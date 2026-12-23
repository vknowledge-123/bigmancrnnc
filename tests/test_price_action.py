from datetime import date,datetime,timedelta

import pytest

from app.models import Bar,OptionBar,Dataset,Settings,BacktestRequest,FixedHistoryRequest,IST
from app.price_action import entry_signal,MissingPatternData
from app.strategy import strikes
from app.backtest import run_backtest
from app.history import download_fixed_history,validate_dataset


START=datetime(2026,10,26,9,25,tzinfo=IST)


def bars(values,bear=False,start=START):
    result=[]
    for i,(op,hi,lo,cl) in enumerate(values):
        if bear:op,hi,lo,cl=50000-op,50000-lo,50000-hi,50000-cl
        result.append(Bar(timestamp=start+timedelta(minutes=i),open=op,high=hi,low=lo,close=cl))
    return result


def pattern(bear=False):
    return bars([(25010,25012,24998,25000),(25000,25020,24999,25015),
        (25015,25030,25010,25025),(25025,25027,24999,25002),(25002,25031,25000,25028)],bear)


def previous(bear=False):
    return Bar(timestamp=START.replace(day=23,hour=0,minute=0),open=25000,
        close=24900 if bear else 25100,high=25200,low=24800)


def opening_history(bear=False):
    # A completed opening range followed by a sweep before the configured scan.
    return bars([(25000,25002,24998,25000)]*3+
                [(25000,25002,24997,25000)]+[(25000,25002,24998,25000)]*6,
                bear,start=START.replace(minute=15))


def signal_with_sweep(rows, prior, day, config, asof=None):
    return entry_signal(opening_history(prior.close<prior.open)+rows,prior,day,config,asof)


def settings(**kwargs):
    return Settings(entry_confirmation='price_action',strategy='credit_spread',exit_time='09:34',
        **kwargs)


@pytest.mark.parametrize('bear',[False,True])
def test_breakout_retest_then_confirmation_mirrored(bear):
    rows=pattern(bear);s=settings()
    signal,audit=signal_with_sweep(rows,previous(bear),START.date(),s,START+timedelta(minutes=5))
    assert signal==START+timedelta(minutes=5)
    assert audit['initial_start']==rows[1].timestamp.isoformat()
    assert audit['anchor']==(25001 if bear else 24999)
    assert audit['retest_candle']==rows[3].timestamp.isoformat()
    assert audit['confirmation_candle']==rows[4].timestamp.isoformat()
    assert audit['initial_rule']=='opposite_candle_breakout'


@pytest.mark.parametrize('bear',[False,True])
def test_two_same_colour_candles_need_no_opposite_breakout(bear):
    rows=bars([(25000,25012,24998,25010),(25010,25022,25009,25020),
               (25020,25022,24998,25000),(25000,25024,24999,25023)],bear)
    signal,audit=signal_with_sweep(rows,previous(bear),START.date(),settings(),START+timedelta(minutes=4))
    assert signal==START+timedelta(minutes=4)
    assert audit['initial_rule']=='two_consecutive_candles'
    assert audit['anchor']==(25002 if bear else 24998)


def test_initial_move_and_in_progress_confirmation_do_not_enter():
    rows=pattern()
    assert signal_with_sweep(rows,previous(),START.date(),settings(),START+timedelta(minutes=2))[0] is None
    signal,audit=signal_with_sweep(rows,previous(),START.date(),settings(),START+timedelta(minutes=4,seconds=59))
    assert signal is None and audit['stage']=='waiting_confirmation'


def test_later_prices_cannot_change_first_signal():
    rows=pattern()
    first=signal_with_sweep(rows,previous(),START.date(),settings(),START+timedelta(minutes=5))
    rows+=bars([(26000,27000,24000,25000)],start=START+timedelta(minutes=5))
    assert signal_with_sweep(rows,previous(),START.date(),settings(),START+timedelta(minutes=6))==first


def test_no_retest_no_signal():
    rows=pattern()
    rows[3].low=25000 # one point above the required 24999 touch
    signal,audit=signal_with_sweep(rows,previous(),START.date(),settings(),START+timedelta(minutes=5))
    assert signal is None and audit['stage']=='waiting_retest'


def test_missing_minute_is_not_silently_aggregated():
    rows=pattern();rows.pop(2)
    with pytest.raises(MissingPatternData,match='09:27'):
        signal_with_sweep(rows,previous(),START.date(),settings(),START+timedelta(minutes=5))


def test_latest_red_candle_sets_confirmation_level():
    rows=pattern()[:4]
    rows+=bars([(25020,25040,24998,25000),(25000,25035,24999,25030)],start=START+timedelta(minutes=4))
    signal,audit=signal_with_sweep(rows,previous(),START.date(),settings(),START+timedelta(minutes=6))
    assert signal is None and audit['stage']=='waiting_confirmation'


def test_timeframe_uses_complete_session_aligned_candles():
    # Expand each pattern candle into five minute candles; each aggregate has its intended OHLC.
    frames=pattern();expanded=[]
    for i,b in enumerate(frames):
        for j in range(5):
            expanded.append(b.model_copy(update={'timestamp':START+timedelta(minutes=5*i+j)}))
    s=Settings(entry_confirmation='price_action',pa_timeframe_minutes=5,exit_time='10:00')
    assert signal_with_sweep(expanded,previous(),START.date(),s,START+timedelta(minutes=24,seconds=59))[0] is None
    assert signal_with_sweep(expanded,previous(),START.date(),s,START+timedelta(minutes=25))[0]==START+timedelta(minutes=25)


def dataset(bear=False):
    s=settings();rows=pattern(bear)
    # Entry spot is deliberately different from the initial move's spot.
    rows+=bars([(25100,25101,25099,25100)]*5,bear,start=START+timedelta(minutes=5))
    entry=START+timedelta(minutes=5);expiry=date(2026,10,29)
    legs=strikes(rows[5].open,'bearish' if bear else 'bullish',s);options=[]
    for bar in rows[5:]:
        for l in legs:
            price=10 if l['side']>0 else 30
            options.append(OptionBar(timestamp=bar.timestamp,expiry=expiry,strike=l['strike'],
                option_type=l['option_type'],lot_size=65,open=price,high=price+1,low=price-1,close=price))
    ds=Dataset(name='Price action',daily=[previous(bear)],spot=opening_history(bear)+rows,options=options)
    req=BacktestRequest(dataset_id='pa',start_date=START.date(),end_date=START.date(),settings=s)
    return ds,req


@pytest.mark.parametrize('bear',[False,True])
def test_backtest_selects_strikes_at_confirmed_entry_not_scan_start(bear):
    ds,req=dataset(bear);result=run_backtest(ds,req);day=result['days'][0]
    assert day['status']=='closed' and day['entry_time'][11:16]=='09:30'
    assert day['spot']==(24900 if bear else 25100)
    assert day['entry_confirmation']['stage']=='confirmed'
    assert day['selected_legs']==strikes(day['spot'],day['bias'],req.settings)


def test_no_confirmation_download_saves_spot_without_requesting_options():
    ds,req=dataset()
    # Every candle is red: bullish initial move never forms.
    for b in ds.spot:b.open=b.high;b.close=b.low
    class Broker:
        def daily(self,*a):return ds.daily
        def spot_history(self,*a):return ds.spot
        def resolve(self,*a):raise AssertionError('Must not fetch option contracts without an entry')
    downloaded=download_fixed_history(Broker(),FixedHistoryRequest(session_date=req.start_date,
        expiry_date='2026-10-29',historical_lot_size=65,settings=req.settings))
    assert downloaded.options==[] and downloaded.metadata['no_entry_signal']
    validate_dataset(downloaded)
    result=run_backtest(downloaded,req)
    assert result['metrics']['skipped']==1 and result['metrics']['incomplete']==0


def test_direct_history_uses_confirmed_spot_for_contract_resolution():
    ds,req=dataset();seen=[]
    class Broker:
        def daily(self,*a):return ds.daily
        def spot_history(self,*a):return ds.spot
        def resolve(self,legs,expiry):
            seen.extend(legs)
            return [{**l,'expiry':str(expiry),'lot_size':65,'security_id':str(i)} for i,l in enumerate(legs)]
        def option_history(self,day,c):
            return [Bar(**{k:v for k,v in b.model_dump().items() if k not in ('expiry','strike','option_type','lot_size')})
                    for b in ds.options if b.strike==c['strike'] and b.option_type==c['option_type']]
    result=download_fixed_history(Broker(),FixedHistoryRequest(session_date=req.start_date,
        expiry_date='2026-10-29',historical_lot_size=65,settings=req.settings))
    assert seen==strikes(25100,'bullish',req.settings)
    assert result.metadata['selection_time'][11:16]=='09:30'
    assert run_backtest(result,req)['metrics']['trades']==1


def test_delta_selection_receives_confirmed_entry_time(monkeypatch):
    ds,req=dataset();req.settings.selection_mode='delta';seen=[]
    def select(data,entry,expiry,bias,settings):
        seen.append(entry)
        return strikes(25100,bias,settings),{'method':'test'}
    monkeypatch.setattr('app.backtest.historical_delta_legs',select)
    result=run_backtest(ds,req)
    assert result['metrics']['trades']==1
    assert seen==[START+timedelta(minutes=5)]


def test_retest_and_confirmation_cannot_be_same_candle():
    rows=pattern()[:3]
    # Red candle establishes the high, but does not touch the anchor.
    rows+=bars([(25025,25027,25001,25002),(25002,25040,24999,25035)],start=START+timedelta(minutes=3))
    signal,audit=signal_with_sweep(rows,previous(),START.date(),settings(),START+timedelta(minutes=5))
    assert signal is None and audit['stage']=='waiting_confirmation'


def test_confirmation_at_squareoff_does_not_open_position():
    s=settings();s.exit_time='09:30'
    signal,audit=signal_with_sweep(pattern(),previous(),START.date(),s)
    assert signal is None


@pytest.mark.parametrize('bear',[False,True])
def test_opening_sweep_required_even_when_pattern_completes(bear):
    opening=bars([(25000,26000,24000,25000)]*10,bear,start=START.replace(minute=15))
    signal,audit=entry_signal(opening+pattern(bear),previous(bear),START.date(),settings(),START+timedelta(minutes=5))
    assert signal is None and audit['stage']=='waiting_sweep'
    assert audit['opening_range_low']==24000 and audit['opening_range_high']==26000


@pytest.mark.parametrize('bear',[False,True])
def test_touch_is_not_sweep_and_unfinished_wick_does_not_activate(bear):
    rows=opening_history(bear)
    rows[3]=rows[2].model_copy(update={'timestamp':rows[3].timestamp})
    end=START.replace(minute=25)
    signal,audit=entry_signal(rows,previous(bear),START.date(),settings(),end)
    assert signal is None and audit['stage']=='waiting_sweep'
    wick=bars([(25000,25002,24997,25000)],bear)[0]
    signal,audit=entry_signal(rows+[wick],previous(bear),START.date(),settings(),end+timedelta(seconds=59))
    assert audit['stage']=='waiting_sweep'
    signal,audit=entry_signal(rows+[wick],previous(bear),START.date(),settings(),end+timedelta(minutes=1))
    assert signal is None and audit['stage']=='waiting_initial_move'
    assert audit['activation_time']==(end+timedelta(minutes=1)).isoformat()
    assert 'initial_start' not in audit


@pytest.mark.parametrize('bear',[False,True])
def test_directional_gap_bypasses_sweep(bear):
    opening=bars([(25300,26000,24000,25300)]*10,bear,start=START.replace(minute=15))
    signal,audit=entry_signal(opening+pattern(bear),previous(bear),START.date(),settings(),START+timedelta(minutes=5))
    assert signal==START+timedelta(minutes=5)
    assert audit['sweep_required'] is False and 'sweep_candle' not in audit
    assert 'open_' in audit['activation_reason']


@pytest.mark.parametrize('bear',[False,True])
@pytest.mark.parametrize('opening_price',[25200,24700])
def test_equal_previous_extreme_or_opposite_gap_does_not_bypass(bear,opening_price):
    opening=bars([(opening_price,26000,24000,opening_price)]*10,bear,start=START.replace(minute=15))
    signal,audit=entry_signal(opening+pattern(bear),previous(bear),START.date(),settings(),START+timedelta(minutes=5))
    assert signal is None and audit['sweep_required'] and audit['stage']=='waiting_sweep'


@pytest.mark.parametrize('missing',[0,1,2])
def test_missing_opening_minute_rejected(missing):
    rows=opening_history();rows.pop(missing)
    with pytest.raises(MissingPatternData,match=f'09:{15+missing}'):
        entry_signal(rows+pattern(),previous(),START.date(),settings(),START+timedelta(minutes=5))


def test_opening_range_not_known_before_0918():
    rows=opening_history()
    signal,audit=entry_signal(rows,previous(),START.date(),settings(),START.replace(minute=17,second=59))
    assert signal is None and audit['stage']=='waiting_opening_range'
    assert 'opening_range_low' not in audit


def test_all_three_opening_extremes_used_and_locked():
    rows=opening_history()
    rows[0].low=24996;rows[1].high=25005;rows[2].low=24995
    # The old sweep (24997) no longer breaks the actual first-three low.
    signal,audit=entry_signal(rows,previous(),START.date(),settings(),START)
    assert signal is None and audit['stage']=='waiting_sweep'
    assert audit['opening_range_low']==24995 and audit['opening_range_high']==25005


@pytest.mark.parametrize('bear',[False,True])
def test_pattern_before_sweep_is_discarded_and_fresh_pattern_required(bear):
    rows=bars([(25000,25050,24950,25000)]*10,bear,start=START.replace(minute=15))+pattern(bear)
    rows+=bars([(25000,25050,24949,25000)],bear,start=START+timedelta(minutes=5))
    rows+=bars([(b.open,b.high,b.low,b.close) for b in pattern()],bear,start=START+timedelta(minutes=6))
    s=settings();s.exit_time='10:00'
    signal,audit=entry_signal(rows,previous(bear),START.date(),s,START+timedelta(minutes=6))
    assert signal is None and audit['stage']=='waiting_initial_move'
    signal,audit=entry_signal(rows,previous(bear),START.date(),s,START+timedelta(minutes=11))
    assert signal==START+timedelta(minutes=11)
    assert audit['initial_start']==(START+timedelta(minutes=7)).isoformat()


def test_backtest_without_sweep_skips_despite_complete_pattern():
    ds,req=dataset()
    ds.spot[:10]=bars([(25000,26000,24000,25000)]*10,start=START.replace(minute=15))
    day=run_backtest(ds,req)['days'][0]
    assert day['status']=='skipped' and day['entry_confirmation']['stage']=='waiting_sweep'


@pytest.mark.parametrize('missing',[0,1,2])
def test_saved_dhan_history_repairs_opening_minutes_without_mutating_original(missing):
    from app.backtest_history import run_with_history
    ds,req=dataset();ds.source='dhan_fixed'
    fresh=ds.spot[:];ds.spot.pop(missing)
    original=len(ds.spot)
    class Broker:
        def spot_history(self,day):return fresh
    result,repaired=run_with_history(ds,req,lambda:Broker())
    assert result['metrics']['trades']==1 and result['metrics']['incomplete']==0
    assert len(ds.spot)==original and len(repaired.spot)==original+1
    assert result['spot_history_completion'][0]['status']=='complete'


@pytest.mark.parametrize('failure',['unavailable','missing','conflict'])
def test_missing_spot_repair_never_invents_or_overwrites_candles(failure):
    from app.backtest_history import run_with_history
    from app.dhan import BrokerError
    ds,req=dataset();ds.source='dhan_fixed';fresh=[b.model_copy() for b in ds.spot];ds.spot.pop(0)
    class Broker:
        def spot_history(self,day):
            if failure=='unavailable':raise BrokerError('Unavailable')
            if failure=='missing':return ds.spot
            fresh[1].volume+=1
            return fresh
    result,repaired=run_with_history(ds,req,lambda:Broker())
    assert repaired is ds and result['metrics']['incomplete']==1
    assert result['spot_history_completion'][0]['status']=='unavailable'


def test_csv_missing_opening_candle_is_not_replaced_by_broker():
    from app.backtest_history import run_with_history
    ds,req=dataset();ds.source='csv';ds.spot.pop(0)
    def forbidden():raise AssertionError('CSV should retain its own source')
    result,repaired=run_with_history(ds,req,forbidden)
    assert repaired is ds and result['metrics']['incomplete']==1


def test_backtest_one_second_target_keeps_minute_proxy_and_completed_greeks():
    ds,req=dataset()
    day=run_backtest(ds,req)['days'][0]
    assert day['entry_time'][11:19]=='09:30:01'
    assert day['entry_confirmation']['signal_time'][11:19]=='09:30:00'
    assert day['entry_confirmation']['entry_not_before']==day['entry_time']
    assert day['entry_price_bar_time'][11:19]=='09:30:00'
    assert day['entry_fill_model']=='minute_open_proxy'
    assert day['entry_greeks']['candle_start'][11:19]=='09:29:00'
    assert day['entry_greeks']['asof'][11:19]=='09:30:00'
    assert day['intraday_curve'][0]['time'][11:19]=='09:31:00'
