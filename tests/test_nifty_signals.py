from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.models import Bar, IST
from app.nifty_buy import snapshot, BuyControls
from app.nifty_signals import SignalCharts, chart_bias, closed_index, markers, pending_sweeps
from app.stock_models import stock_defaults
from app.store import Store
from test_api_dhan import client

OPEN=datetime(2026,12,15,9,15,tzinfo=IST)
DAY=str(OPEN.date())
M=timedelta(minutes=1)
PREFIX='/api/nifty-buy/signals'


def candle(i, o=25000, h=25005, l=24998, c=25001):
    return Bar(timestamp=OPEN+i*M,open=o,high=h,low=l,close=c)


def signal(i=1, direction='bullish', **kw):
    return dict(stage='confirmed',bias=direction,signal_time=(OPEN+i*M).isoformat(),
                entry_setup='sweep_'+direction,**kw)


def test_completed_candles_only():
    rows=[candle(2),candle(0),candle(1),candle(-1440)]
    index=closed_index(rows,OPEN.date(),OPEN+2*M+timedelta(seconds=59))
    assert list(index)==[OPEN,OPEN+M]
    with pytest.raises(ValueError,match='unique'):
        closed_index(rows+[candle(0)],OPEN.date(),OPEN+M)
    assert not markers(dict(signal=signal(3)),index,OPEN+2*M)
    assert not markers(dict(signal=dict(stage='waiting',virtual_reversals=[signal()])),index,OPEN+2*M)


@pytest.mark.parametrize('direction,name,edge', [('bullish','Double bottom','low'),('bearish','Double top','high')])
def test_chart_preserves_both_levels_and_times_without_future_extremes(direction,name,edge):
    rows={OPEN+i*M:candle(i) for i in range(10)}
    first,second=(25000,24999) if direction=='bullish' else (25002,25004)
    audit=signal(9,direction,sweep_level=first,sweep_candle=(OPEN+3*M).isoformat(),
                 retest_rule='updated_day_extreme_sweep',retest_level=second,retest_candle=(OPEN+6*M).isoformat(),
                 confirmation_level=25001)
    mark,=markers({'signal':audit},rows,OPEN+10*M)
    assert mark['setup_label']==name
    assert [(l['label'],l['price'],l['time']) for l in mark['levels']]==[
        ('Opening '+edge,first,audit['sweep_candle']),('Updated '+edge,second,audit['retest_candle'])]
    audit.update(stage='waiting_confirmation')
    waiting={'stage':'waiting_directional_confirmation','bias':direction,'directions':{direction:audit}}
    for key in ('signal','nifty_confirmation'):
        assert not markers({key:waiting},rows,OPEN+10*M)
        watches=pending_sweeps({key:waiting},dict(list(rows.items())[:6]))
        assert len(watches)==1 and watches[0]['levels']==mark['levels'][:1]
    waiting['bias']='bearish' if direction=='bullish' else 'bullish'
    assert not pending_sweeps({'signal':waiting},rows)


def test_early_and_round_setups_label_actual_levels():
    rows={OPEN:candle(0)}
    def read(key,**kw):
        audit=dict(signal(),entry_setup=key,sweep_candle=OPEN.isoformat(),**kw)
        return markers({'signal':audit},rows,OPEN+M)[0]
    early=read('early_low_rejection',swept_swing_lows=[{'price':24999},{'price':25000}])
    assert [l['price'] for l in early['levels']]==[24999,25000]
    pdh=read('early_high_rejection',sweep_level=25004)
    assert pdh['levels'][0]['label']=='Previous high'
    rounded=read('sweep_bullish',round_entry=True,sweep_level=24999,round_level=25000)
    assert rounded['setup_label']=='Round-number reversal' and rounded['levels'][0]['price']==24999
    assert read('nifty_stop_reentry',level=25000)['levels'][0]['kind']=='reversal'
    assert not read('forced_bullish')['levels']


def test_daily_bias_survives_reentry_and_skipped_sessions():
    daily=dict(bias='bearish',reason='previous_daily_bearish')
    first=dict(nifty_confirmation=signal(daily_bias=daily))
    assert chart_bias(dict(trades=[first],nifty_confirmation=signal()))==daily
    assert chart_bias(dict(signal=dict(stage='waiting_directional_confirmation',daily_bias=daily)))==daily
    assert chart_bias(dict(signal=signal(),bias='bullish')) is None
    assert chart_bias(dict(signal=signal(mode='forced_direction')))['bias'] is None
    assert chart_bias(dict(daily_bias=dict(bias='bearish',reason='explicit_direction_override')))['bias'] is None


def test_saved_range_auth_markers_and_delayed_entry(client):
    c,app=client
    store=app.state.store
    data=app.state.stock_data
    data.chunk(f'v1:NIFTY:minute:{DAY}:{DAY}',lambda:[candle(i) if i!=4 else candle(i,25002,25003,24993,24994) for i in range(6)])
    audit=signal(1,'bearish',daily_bias=dict(bias='mixed',reason='green_lower_low'))
    retry=signal(5,'bearish')
    retry['entry_setup']='nifty_stop_reentry'
    trade=dict(nifty_confirmation=audit,reference_close=25001,entry_time=(OPEN+2*M+timedelta(seconds=1)).isoformat())
    session=dict(date=DAY,status='complete',trades=[trade,dict(nifty_confirmation=retry)],signal=audit)
    store.put('nifty_buy_result','run',dict(sessions=[session]))
    store.put('nifty_buy_summary','run',dict(name='Example',created_at=OPEN.isoformat()))
    assert c.get(PREFIX+'/runs').json()['runs'][0]['name']=='Example'
    url=PREFIX+'/history/run'
    d=c.get(url).json()
    assert d['dates']==[DAY] and len(d['candles'])==6
    assert d['daily_bias']==audit['daily_bias']
    a,b=d['signals']
    assert a['time']==OPEN.isoformat() and a['known_at']==audit['signal_time']
    assert a['option_type']=='PE' and a['strike']==25100 and a['price']==25001
    assert a['entry_time']==trade['entry_time']
    assert b['time']==(OPEN+4*M).isoformat() and b['setup']=='nifty_stop_reentry'
    assert c.get(url+'?day=2026-12-16').status_code==404
    assert c.get(PREFIX+'/history/missing').status_code==404
    c.post('/api/logout',json={})
    for route in ('/history/run','/runs','/live'):
        assert c.get(PREFIX+route).status_code==401


def test_saved_dataset_uses_embedded_minutes_and_labels_unfilled(client):
    c,app=client
    store=app.state.store
    rows=[candle(i).model_dump(mode='json') for i in (0,2)]
    store.put('dataset','import',dict(spot=rows))
    store.put('nifty_buy_result','example',dict(dataset_id='import',sessions=[
        dict(date=DAY,status='incomplete',reason='Missing option candle',trades=[],signal=signal())]))
    d=c.get(PREFIX+'/history/example').json()
    assert d['missing']==1 and len(d['candles'])==2
    assert d['signals'][0]['status']=='Signal only' and d['signals'][0]['entry_time'] is None


@pytest.mark.parametrize('mode',['paper','live'])
def test_active_session_reuses_feed_and_never_places_orders(tmp_path,mode):
    store=Store(tmp_path)
    session=dict(engine='nifty_buy',mode=mode,date=DAY,status='watching',trades=[],
                 daily_bias=dict(bias='mixed',reason='daily_resistance_break'),
                 setup=dict(nifty_confirmation=signal(),reference_close=25001))
    store.put('stock_session','id',session)
    market=SimpleNamespace(nifty=[candle(0),candle(1)])
    unavailable=lambda:pytest.fail('Must not invoke a broker or preview')
    charts=SignalCharts(store,None,unavailable,unavailable,SimpleNamespace(markets={'id':market}))
    result=charts.live(OPEN+M)
    assert result['daily_bias']==session['daily_bias']
    assert len(result['candles'])==1 and result['signals'][0]['status']=='Pending'
    session.update(current=dict(nifty_confirmation=signal(),entry_qty=65))
    store.put('stock_session','id',session)
    assert charts.live(OPEN+M+timedelta(seconds=3))['signals'][0]['status']=='Entered'
    assert 'current' in store.get('stock_session','id')


def test_live_preview_runs_real_opening_rule_only_after_close(tmp_path):
    store=Store(tmp_path)
    settings=snapshot(stock_defaults('nifty50'),BuyControls())
    rows=[candle(0,25004,25005,24998,25000),candle(1,25000,25004,24999,25003)]
    calls=[]
    class Market:
        def daily(self,*args):
            return [candle(-4*1440,24950,24972,24940,24968),candle(-1440,24970,24995,24960,24992)]
        def spot_history(self,day):
            calls.append(day)
            return rows if day==OPEN.date() else []
    charts=SignalCharts(store,None,Market,lambda:settings,None)
    assert not charts.live(OPEN)['candles'] and not calls
    watching=charts.live(OPEN+M)
    assert not watching['signals'] and watching['daily_bias']['bias']=='bullish'
    before=len(calls)
    assert not charts.live(OPEN+M+timedelta(seconds=59))['signals'] and len(calls)==before
    result=charts.live(OPEN+2*M)
    assert result['status']=='live'
    assert result['daily_bias']==watching['daily_bias']
    entry=result['signals'][0]
    assert entry['direction']=='bullish' and entry['price']==25003 and entry['strike']==25000
    assert entry['setup']=='gap_second_bullish' and entry['status']=='Signal only'
    assert all(level['kind']=='zone' for level in entry['levels'])
    assert not store.list('stock_session')
    assert charts.live(OPEN+4*M)['status']=='delayed'
    assert charts.live(OPEN+4*M)['daily_bias']==watching['daily_bias']
    assert not charts.live(OPEN+4*M)['signals']
