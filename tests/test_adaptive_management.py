from datetime import datetime,timedelta
from copy import deepcopy
import pytest
from app.market_context import market_context,context_from_rows
from app.adaptive_greeks import hedge_gate,estimated_greeks,chain_exposure
from app.models import Bar,IST,Settings
from app.backtest import run_backtest
from test_directional_adjustment import fixture,paper_env


def test_context_ignores_unfinished_and_future_candles():
    ds,req=fixture();at=datetime(2026,11,26,10,16,tzinfo=IST)
    before=market_context(ds.spot,ds.daily,at.date(),at)
    for b in ds.spot:
        if b.timestamp>=at:b.high=90000;b.low=1;b.close=30000
    assert market_context(ds.spot,ds.daily,at.date(),at+timedelta(seconds=30))==before
    assert before['management_event']['bias']=='bullish'
    assert before['management_event']['time']==at.isoformat()
    assert any(l['name']=='round_25000' for l in before['levels'])


def test_confirmed_swings_require_two_completed_right_candles():
    ds,_=fixture();rows=deepcopy(ds.spot[:7])
    for b,h in zip(rows,[25002,25003,25010,25004,25003,25002,25003]):b.high=h
    # context tests latest candle using levels known BEFORE it.
    early=context_from_rows(rows[:5],ds.daily[-1])
    later=context_from_rows(rows[:6],ds.daily[-1])
    assert not any(l['name']=='swing_high' for l in early['levels'])
    p=next(l for l in later['levels'] if l['name']=='swing_high')
    assert p['price']==25010 and p['known_at'][11:16]=='09:20'
    assert later['fibonacci']['bearish']['anchor_known_at']==p['known_at']


def test_wick_sweep_reclaim_does_not_add_hedge():
    ds,_=fixture();at=datetime(2026,11,26,10,16,tzinfo=IST)
    b=ds.spot[60];b.high=25030;b.close=25000
    context=market_context(ds.spot,ds.daily,at.date(),at)
    assert context['management_event'] is None
    assert any(e['event']=='sweep_above_reject' and e['level']=='day_high' for e in context['level_events'])


def test_two_closed_breaks_of_previous_day_level_without_new_day_low():
    ds,_=fixture();previous=Bar(timestamp=ds.daily[-1].timestamp,open=25000,high=25100,low=24950,close=24990)
    rows=deepcopy(ds.spot[:62]);rows[30].low=24900
    rows[60].open=25000;rows[60].close=24940;rows[60].low=24930
    rows[61].open=24940;rows[61].close=24930;rows[61].low=24920
    assert context_from_rows(rows[:61],previous)['management_event'] is None
    event=context_from_rows(rows,previous)['management_event']
    assert event['reason']=='two_closes_below_previous_day_low' and event['time'][11:16]=='10:17'


@pytest.mark.parametrize('current,added,pnl,expected',[(10,-8,-100,True),(-10,8,-100,True),(10,3,-100,False),(10,-25,-100,False),(10,-.5,-100,False),(10,-8,100,False),(None,-8,-100,False)])
def test_adaptive_gate_limits_directional_exposure(current,added,pnl,expected):
    assert hedge_gate(current,added,pnl)[0] is expected


def test_greeks_are_quantity_weighted_and_identity_checked():
    chain={'oc':{'25000.000000':{'ce':{'security_id':'x','greeks':{'delta':.4,'gamma':.01,'theta':-2,'vega':3}}}}}
    legs=[dict(strike=25000,option_type='CE',security_id='x',quantity=-65)]
    result=chain_exposure(chain,legs,datetime(2026,11,26,10,16,tzinfo=IST))
    assert result['totals']==dict(delta=-26,gamma=-.65,theta=130,vega=-195)
    legs[0]['security_id']='other'
    with pytest.raises(ValueError,match='identity'):chain_exposure(chain,legs,datetime.now(IST))


def setup_adaptive_paper(tmp_path,bad=False):
    ex,broker,row,s,now=paper_env(tmp_path)
    s.management_mode='adaptive_v1';row['settings']=s.model_dump();ex.save(row)
    base=ex.get_quotes;short_price=[40.];calls=[]
    def quotes(*a):
        out=base(*a);out['25150CE'].update(ltp=short_price[0],bid=short_price[0],ask=short_price[0]);return out
    ex.get_quotes=quotes
    def chain(expiry):
        calls.append(now[0]);oc={}
        for k,t,d in [(25150,'CE',.3),(25250,'CE',.1),(24850,'PE',-.8 if bad else -.3),(24750,'PE',-.1)]:
            oc.setdefault(str(k),{})[t.lower()]=dict(security_id=str(k)+t,greeks=dict(delta=d,gamma=.001,vega=2,theta=-1))
        return dict(last_price=25020,oc=oc)
    broker.chain=chain;now[0]=now[0].replace(hour=10,minute=16,second=0)
    return ex,broker,row,s,now,short_price,calls


def test_paper_context_once_per_minute_hedges_then_frozen_stop(tmp_path):
    ex,b,row,s,now,price,calls=setup_adaptive_paper(tmp_path)
    ex.step(row);assert row['current_greeks']['totals']['delta']==pytest.approx(-13)
    ex.step(row);assert len(calls)==1
    child=ex.store.get('session',row['hedge_id']);ex.step(child)
    assert all(l['qty']==0 for l in child['legs'])
    now[0]+=timedelta(seconds=1)
    for _ in range(3):ex.step(child)
    assert child['status']=='open' and child['adaptive_gate']['allowed']
    price[0]=55
    ex.step(row)
    assert row['exit_requested'] and row['exit_reason']=='stop_loss'
    assert ex.store.get('session',child['id'])['exit_requested']


def test_paper_rejects_hedge_that_would_increase_risk(tmp_path):
    ex,b,row,s,now,price,calls=setup_adaptive_paper(tmp_path,bad=True)
    ex.step(row);child=ex.store.get('session',row['hedge_id']);now[0]+=timedelta(seconds=1);ex.step(child)
    assert child['status']=='skipped' and child['orders']==[] and all(l['qty']==0 for l in child['legs'])
    assert not child['adaptive_gate']['allowed']


def test_failed_greeks_block_new_exposure_but_do_not_block_stop(tmp_path):
    ex,b,row,s,now,price,calls=setup_adaptive_paper(tmp_path)
    b.chain=lambda _:{}
    ex.step(row);assert row['context_issue'] and not row.get('hedge_id')
    price[0]=55;ex.step(row)
    assert row['exit_requested'] and row['exit_reason']=='stop_loss'


def test_adaptive_backtest_preserves_initial_credit_stop(monkeypatch):
    ds,req=fixture();req.settings.management_mode='adaptive_v1'
    for bar in ds.options:
        if bar.strike==25150 and bar.timestamp.strftime('%H:%M')>='10:15':
            p=55 if bar.timestamp.strftime('%H:%M')>='10:18' else 40
            bar.open=bar.close=bar.high=bar.low=p
    def greeks(index,spot,stamp,expiry,positions,s):
        delta=sum((-0.2 if l['option_type']=='CE' else .12)*abs(l['quantity'])/2 for l in positions)
        return dict(totals=dict(delta=delta),method='test')
    monkeypatch.setattr('app.option_adjustments.historical_exposure',greeks)
    day=run_backtest(ds,req)['days'][0]
    assert day['status']=='closed' and day['reason']=='stop_loss' and day['exit_time'][11:16]=='10:19'
    assert len(day['baskets'])==2 and day['frozen_exit_credit']==1300
    assert day['management_log'][-1]['action']=='stop_loss'
