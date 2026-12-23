"""Opening-range invalidation applies only to unfilled gap retracements."""
from datetime import timedelta

import pytest

from app.nifty_bias import first_entry
from app.nifty_buy_backtest import run
from app.nifty_buy_minutes import BuyMinutes
from app.nifty_buy_risk import MINUTE
from app.opening_stock_signals import gap_rejection
from app.stock_backtest import replay_day
from app.stock_execution import StockExecutor
from app.stock_models import StockStartRequest,stock_defaults
from app.store import Store
from test_nifty50 import fixture
from test_nifty_buy import env
from test_nifty_sweep_premium import gap_setup
from test_opening_stock_signals import bars, daily, OPEN
from test_stocks import Broker,Market


def scan(values,bear=False,asof=None):
    rows=bars(values,bear)
    return first_entry(rows,daily(bear),OPEN.date(),stock_defaults('nifty50').nifty,
                       asof=asof or rows[-1].timestamp+MINUTE,
                       allowed_setups=['gap_retracement_bearish' if bear else 'gap_retracement_bullish'])


@pytest.mark.parametrize('bear',[False,True])
@pytest.mark.parametrize('when',['before_zone','zone','confirmation'])
def test_first_wick_break_cancels_rest_of_day(bear,when):
    first=(120,130,115,125)
    red=(125,126,121,122)
    green=(122,124,122,123)
    values={'before_zone':[first,(119,120,114,118),red,green],
            'zone':[first,(125,126,114,122),green],
            'confirmation':[first,red,(122,124,114,123)]}[when]
    values.extend([red,green,red,green])
    broken=OPEN+(2 if when=='confirmation' else 1)*MINUTE
    assert not scan(values,bear,broken+MINUTE-timedelta(seconds=1))[1].get('gap_invalidation')
    at,a=scan(values,bear)
    if bear:
        assert at is None and a['gap_invalidation'] is None
        at,a=scan(values+[(122,128,121,127)],bear)
        assert at and a['special_rule']=='gap_down_green_low_break'
        return
    assert at is None and a['gap_invalidation']['time']==broken.isoformat()
    assert a['gap_invalidation']['level']==(85 if bear else 115)
    assert a['gap_invalidation']['side']==('high' if bear else 'low')


@pytest.mark.parametrize('bear',[False,True])
def test_touch_is_valid_and_later_low_only_matters_while_waiting(bear):
    values=[(120,130,115,125),(125,126,115,122),(122,124,115,123),(123,125,114,122)]
    if bear:values[2]=(122,128,115,127)
    known,a=scan(values,bear)
    assert known==OPEN+3*MINUTE
    rows=bars(values,bear)
    assert gap_rejection(a,known,rows=rows,price=rows[3].open) is None
    if bear:
        assert gap_rejection(a,known+MINUTE,rows=rows,price=rows[3].close) is None
        return
    assert gap_rejection(a,known+MINUTE,rows=rows,price=rows[3].close)
    assert a['gap_invalidation']['time']==known.isoformat()
    assert gap_rejection(a,known+2*MINUTE,price=rows[3].open)


@pytest.mark.parametrize('bear',[False,True])
def test_entry_minute_open_blocks_but_future_wick_does_not(bear):
    d,s=gap_setup(bear)
    s.nifty.exit_time='09:19'  # Fixture ends with the 09:18 candle.
    assert run(d,s)['metrics']['trades']==1
    d.spot[-1].open=25031 if bear else 24969
    day=run(d,s)['sessions'][0]
    if bear:assert day['trades'][0]['setup']=='gap_retracement_bearish'
    else:assert day['status']=='skipped' and 'Gap retracement cancelled' in day['reason']


@pytest.mark.parametrize('mode',['live','paper'])
@pytest.mark.parametrize('bear',[False,True])
def test_buy_fresh_quote_rejects_pre_order_break(tmp_path,mode,bear):
    d,s=gap_setup(bear)
    ex,r,b,clock=env(tmp_path,mode,'bearish' if bear else 'bullish')
    r['settings']=s.model_dump(mode='json')
    r.pop('manual_signal_time',None)
    market=ex.market_factory(b,[],OPEN.date(),ex.clock)
    market.context=lambda now:dict(nifty=d.spot,nifty_daily=d.daily,previous_nifty=d.daily[-1])
    ex.markets[r['id']]=market
    cache=ex.buy_minutes=BuyMinutes(b,dict(security_id='900'),OPEN.date())
    cache.poll=lambda now:({}, {v.timestamp:v for v in d.options[:-1]}, '')
    clock[0]=d.spot[-1].timestamp+timedelta(seconds=1)
    b.nifty=25031 if bear else 24969
    ex.step(r)
    if bear:
        assert r['current'] and len(b.sent)==(mode=='live')
    else:
        assert not r['current'] and not b.sent
        assert 'Gap retracement cancelled' in r['message']


@pytest.mark.parametrize('engine',['nifty50','stock_options'])
@pytest.mark.parametrize('bear',[False,True])
def test_break_while_waiting_for_stock_cancels_frozen_signal(tmp_path,engine,bear):
    c,u,s=fixture(bear)
    s.engine=engine
    s.nifty=stock_defaults('nifty50').nifty
    s.nifty.exit_time='09:40'
    s.entry_setups=['gap_retracement_bearish' if bear else 'gap_retracement_bullish']
    s.entry_trigger='stock_confirmation'
    c['nifty_daily']=daily(bear)
    c['previous_nifty']=c['nifty_daily'][-1]
    c['nifty']=bars([(120,130,115,125),(125,126,121,122),(122,124,122,123),
                     (123,125,114,122)]+[(122,125,119,122)]*21,bear)
    if bear:c['nifty'][2].low=c['nifty'][2].close=73
    result=replay_day(c,OPEN.date(),s)
    if bear:assert 'Gap retracement cancelled' not in result['attempts'][0]['reason']
    else:
        assert not result['trades']
        assert 'Gap retracement cancelled' in result['attempts'][0]['reason']
    store=Store(tmp_path)
    store.put('stock_universe','u',u)
    now=[OPEN+3*MINUTE]
    b=Broker()
    ex=StockExecutor(store,lambda:b,lambda:now[0],lambda *args:Market(c,lambda:now[0]))
    r=ex.arm(StockStartRequest(universe_id='u',settings=s,mode='paper'))
    ex.step(r)
    assert r['status']=='waiting_stock'
    now[0]+=MINUTE
    ex.step(r)
    if bear:
        assert r['setup'] and r['status']=='waiting_stock'
        return
    assert 'Gap retracement cancelled' in r['message']
    assert not r.get('setup') and not r['current'] and not b.sent
