from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.models import Bar
from app.nifty_bias import first_entry,index_bias,level_breaks
from app.nifty_buy import BuyControls,snapshot
from app.nifty_buy_backtest import run
from app.nifty_buy_risk import InvalidStop,position_size
from app.nifty_futures import daily_series,near_contract
from app.price_action import entry_signal
from app.stock_models import stock_defaults
from app.stock_strategy import entry_confirmation
from app.store import Store
from test_nifty_buy import env,history,settings
from test_nifty_buy_trailing import OPEN,MINUTE,config,example

DAY=OPEN.date()


def prior(days,high=25400,low=25000):
    return Bar(timestamp=OPEN-timedelta(days=days),open=25100,close=25200,high=high,low=low)


def opening(bear=False,level=25290):
    rows=[(25282,level,25280,25287)]*3+[(25287,25295,25286,25294),(25294,25294,25281,25282)]
    def prices(o,h,l,c):
        if bear:return (o,h,l,c)
        return (50500-o,50500-l,50500-h,50500-c)
    bars=[]
    for i,row in enumerate(rows):
        o,h,l,c=prices(*row)
        bars.append(Bar(timestamp=OPEN+i*MINUTE,open=o,high=h,low=l,close=c))
    return bars


@pytest.mark.parametrize('bear',[True,False])
@pytest.mark.parametrize('engine',['nifty50','stock_options','nifty_buy'])
def test_first_round_reversal(engine,bear):
    s=stock_defaults(engine if engine!='nifty_buy' else 'nifty50')
    if engine=='nifty_buy':s=snapshot(s,BuyControls())
    s.entry_trigger='stock_confirmation'
    rows=opening(bear)
    direction='bearish' if bear else 'bullish'
    key='sweep_'+direction
    info=dict(bias='mixed')
    def scan(known,enabled):
        return first_entry(rows,[prior(2),prior(1)],DAY,s.nifty,known,
                           allowed_setups=enabled,bias_info=info,round_entry=s.use_index_rules())
    at=OPEN+5*MINUTE
    assert scan(at-timedelta(seconds=1),[key])[0] is None
    assert scan(at,[])[0] is None
    stamp,audit=scan(at,[key])
    assert stamp==at and audit['bias']==direction and audit['entry_setup']==key
    assert audit['round_distance']==10 and audit['round_level']==(25300 if bear else 25200)
    assert audit['entry_not_before']==(at+timedelta(seconds=1)).isoformat()
    assert audit['opposite_candle']==rows[3].timestamp.isoformat()
    when,ref=entry_confirmation([rows[4]],DAY,direction,at,at+MINUTE,s,nifty_audit=audit)
    assert when==at and ref['rule']=='round_opening_reversal'
    rows[-1].close=audit['confirmation_level']
    assert scan(at,[key])[0] is None


def test_strict_sweep_outside_band_and_legacy():
    s=stock_defaults('nifty50')
    def scan(bars,enabled=True):
        return entry_signal(bars,prior(1),DAY,s.nifty,OPEN+5*MINUTE,
                            bias_override='bearish',round_entry=enabled)
    assert scan(opening(True,25289.95))[0] is None
    assert scan(opening(True),False)[0] is None
    bars=opening(True)
    for b in bars[:3]:b.high=25295
    assert scan(bars)[1]['stage']=='waiting_sweep'
    assert not stock_defaults('stocks').use_index_rules()


def test_untouched_resistance_break_ignores_candle_colours_and_current_day():
    s=stock_defaults('nifty50')
    rows=[prior(4,25300),prior(3,25290),prior(2,25295),prior(1,25400),prior(0,25999)]
    rows[0].open=25250
    info=index_bias(rows,DAY,s,rows)
    assert info['bias']=='mixed'
    assert [e['source'] for e in info['level_breaks']]==['Nifty spot','Nifty futures']
    event=info['level_breaks'][0]
    assert (event['side'],event['between'],event['level'])==('resistance',2,25300)
    assert index_bias(rows[1:],DAY,s)['bias']=='bullish'
    assert index_bias(rows,DAY,stock_defaults('stocks'))['bias']=='bullish'


@pytest.mark.parametrize('side',['resistance','support'])
@pytest.mark.parametrize('position',[1,2,3])
@pytest.mark.parametrize('distance',[0,0.05])
def test_touch_or_cross_in_any_intervening_session_invalidates_level(side,position,distance):
    def candle(i,value):
        return prior(i,high=25300+value) if side=='resistance' else prior(i,low=25050-value)
    rows=[candle(5,0),candle(4,-1),candle(3,-1),candle(2,-1),candle(1,1)]
    event,=level_breaks(rows,'Nifty spot')
    assert event['side']==side and event['between']==3
    assert event['intervening_extreme']==(25299 if side=='resistance' else 25051)
    assert not level_breaks(rows[:-1]+[candle(1,0)],'Nifty spot')
    rows[position]=candle(5-position,distance)
    # A crossing on day two can itself form a newer, untouched reference.
    assert not any(e['anchor']==str(rows[0].timestamp.date()) for e in level_breaks(rows,'Nifty spot'))


def test_futures_only_support_break_and_missing_data():
    s=stock_defaults('stock_options')
    rows=[prior(5,low=24990),*[prior(i) for i in range(4,0,-1)]]
    fut=[prior(5,low=25050),*[prior(i,low=25060) for i in (4,3,2)],rows[-1],prior(0,low=24000)]
    info=index_bias(rows,DAY,s,fut)
    e,=info['level_breaks']
    assert (info['bias'],e['side'],e['source'],e['between'])==('mixed','support','Nifty futures',3)
    with pytest.raises(ValueError,match='Missing Nifty futures'):index_bias(rows,DAY,s,fut[1:])


@pytest.mark.parametrize('side',['resistance','support'])
@pytest.mark.parametrize('breaker',['Nifty spot','Nifty futures'])
@pytest.mark.parametrize('middle',[1,2])
@pytest.mark.parametrize('distance',[-0.05,0,0.05])
def test_both_markets_must_clear_each_intervening_session(side,breaker,middle,distance):
    def series(offset,values):
        return [prior(4-i,high=25300+offset+v) if side=='resistance'
                else prior(4-i,low=25050+offset-v) for i,v in enumerate(values)]
    values=[0,-1,-1,-1]
    values[middle]=distance
    active=series(0,[0,-1,-1,1])
    other=series(20,values)
    spot,futures=(active,other) if breaker=='Nifty spot' else (other,active)
    # Isolate support from the independent two-green lower-low rule.
    if side=='support':
        for b in spot[-2:]:b.open,b.close=b.close,b.open
    info=index_bias(spot,DAY,stock_defaults('nifty50'),futures)
    assert bool(info['level_breaks'])==(distance<0)
    event,=info['level_breaks'] or info['level_rejections']
    assert event['source']==breaker and event['side']==side
    if distance<0:assert info['bias']=='mixed'
    else:assert info['bias']==('bullish' if side=='resistance' else 'bearish')


def test_skip_invalid_nearest_anchor_but_check_older_valid_one():
    spot=[prior(i,high=h) for i,h in zip(range(5,0,-1),[25400,25300,25250,25250,25500])]
    futures=[prior(i,high=h) for i,h in zip(range(5,0,-1),[25500,25300,25300,25250,25400])]
    info=index_bias(spot,DAY,stock_defaults('nifty50'),futures)
    event,=info['level_breaks']
    assert event['source']=='Nifty spot' and event['level']==25400
    assert event['other_level']==25500 and event['between']==3


def test_spot_break_alone_cannot_bypass_missing_futures():
    from app.dhan import BrokerError
    s=stock_defaults('nifty50')
    spot=[prior(4,25300),prior(3,25290),prior(2,25295),prior(1,25400)]
    def failed(dates):raise BrokerError('Unavailable')
    for missing in (None,spot[1:]):
        with pytest.raises(ValueError,match='Missing Nifty futures'):index_bias(spot,DAY,s,missing)
    with pytest.raises(BrokerError):index_bias(spot,DAY,s,failed)
    with pytest.raises(ValueError,match='Duplicate Nifty futures'):index_bias(spot,DAY,s,spot+spot)
    spot[-1].low-=1
    info=index_bias(spot,DAY,s,failed)
    assert info['bias']=='mixed' and info['reason']=='two_green_lower_low' and not info['level_breaks']


def test_futures_cache_and_contract_filter(tmp_path,monkeypatch):
    def contract(i,days,symbol='NIFTY'):
        return dict(EXCH_ID='NSE',SEGMENT='D',INSTRUMENT='FUTIDX',UNDERLYING_SYMBOL=symbol,
                    SECURITY_ID=str(i),SM_EXPIRY_DATE=str(DAY+timedelta(days=days)))
    ref=near_contract([contract(2,-1),contract(3,0,'BANKNIFTY'),contract(4,3),contract(5,40)],DAY)
    assert ref['security_id']=='4'
    monkeypatch.setattr('app.nifty_futures.now_ist',lambda:OPEN)
    monkeypatch.setattr('app.nifty_futures.reference',lambda *_:ref)
    def call(method,path,params,category):
        assert (method,path,category)==('POST','/charts/historical','history')
        assert (params['exchangeSegment'],params['instrument'],params['expiryCode'])==('NSE_FNO','FUTIDX',1)
        return dict(timestamp=[prior(1).timestamp.timestamp()],open=[100],close=[110],high=[115],low=[99])
    store=Store(tmp_path)
    days=[DAY-timedelta(days=1)]
    assert daily_series(store,lambda:SimpleNamespace(call=call),days)[0].low==99
    assert daily_series(store,lambda:pytest.fail('cache miss'),days)[0].high==115
    with pytest.raises(ValueError,match='completed'):daily_series(store,None,[DAY])


def test_risk_budget_example_caps_and_rejection():
    s=snapshot(stock_defaults('nifty50'),BuyControls(stop_mode='swing_premium'))
    plan=dict(initial_stop_basis='premium',initial_stop=90)
    q=position_size(plan,100,65,s)
    assert (s.sizing_mode,s.risk_per_trade)==('risk',3000)
    assert (q['risk_per_lot'],q['lots'],q['quantity'],q['planned_risk'])==(650,4,260,2600)
    s.option_premium_budget=25000
    assert position_size(plan,100,65,s)['lots']==3
    s.risk_per_trade=649
    with pytest.raises(InvalidStop,match='One lot'):position_size(plan,100,65,s)
    with pytest.raises(InvalidStop,match='below entry'):position_size(plan,89,65,s)


@pytest.mark.parametrize('bear',[True,False])
@pytest.mark.parametrize('size',['risk','manual'])
def test_swing_sizing_keeps_actual_exit_rule(bear,size):
    d=example(bear)
    s=config(bear,sizing_mode=size,stop_mode='swing_premium',option_premium_budget=50000)
    assert run(d,s)['metrics']['skipped']==1
    if bear:d.spot[3].high=25018
    else:d.spot[3].low=24982
    d.options[3].low=142
    for row in d.options:row.lot_size=65
    t=run(d,s)['sessions'][0]['trades'][0]
    assert t['sizing_stop']==140 and t['quantity']==(260 if size=='risk' else 65)
    assert not t['sizing_estimate']
    assert t['initial_stop']==140 and t['stop_basis']=='premium'
    d.options.pop(3)
    assert run(d,s)['metrics']['incomplete']==1


@pytest.mark.parametrize('mode',['live','paper'])
def test_mock_broker_and_backtest_whole_lots(tmp_path,mode):
    ex,r,b,at=env(tmp_path,mode)
    master=b.master()
    b.master=lambda:[dict(row,lot_size=65) for row in master]
    b.premium=99.99
    params=dict(sizing_mode='risk',stop_mode='premium',stop_points=10,option_premium_budget=30000)
    r['settings'].update(params)
    at[0]+=timedelta(seconds=1)
    ex.step(r)
    assert r['current']['quantity']==260
    if mode=='live':assert b.sent[0]['delta']==260
    else:assert not b.sent and r['current']['qty']==260
    d=history()
    for p in d.options:p.lot_size=65;p.open=100
    assert run(d,settings(**params))['sessions'][0]['trades'][0]['quantity']==260


def test_round_sweep_and_close_in_same_minute_only_when_completed():
    s=stock_defaults('nifty50')
    rows=opening(True)
    rows[3]=Bar(timestamp=rows[3].timestamp,open=25288,high=25292,low=25276,close=25277)
    def scan(at):
        return entry_signal(rows,prior(1),DAY,s.nifty,at,bias_override='bearish',round_entry=True)
    at=OPEN+4*MINUTE
    assert scan(at-timedelta(seconds=1))[0] is None
    assert scan(at)[0]==at
    assert scan(at)[1]['opposite_candle']==rows[2].timestamp.isoformat()
