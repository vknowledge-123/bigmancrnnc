from datetime import timedelta
import pytest
from app.nifty_bias import first_entry
from app.stock_models import stock_defaults,StockStartRequest,StockSettings
from app.stock_backtest import replay_day
from app.stock_execution import StockExecutor
from app.store import Store
from app.models import Bar
from test_early_long_expanded import prior,today,OPEN,KEY
from test_nifty50 import fixture
from test_stocks import Market,Broker
from test_stock_options import OptionsBroker,contracts


def scan(values,asof=None,version=3,history=None):
    p,rows=prior();s=stock_defaults('nifty50').nifty;s.bias_rule_version=1
    candles=today(values)
    return first_entry(candles,[p],OPEN.date(),s,asof=asof or candles[-1].timestamp+timedelta(minutes=1),
        allowed_setups=[KEY],early_low_version=version,previous_minutes=rows if history is None else history)


@pytest.mark.parametrize('values,minute',[
 ([(960,970,955,965)],1),
 ([(960,980,950,955),(955,960,954,958)],2),
 ([(960,970,950,960),(960,970,955,961)],2),
 ([(960,970,950,955)]*4+[(955,959,951,956)],5)])
def test_first_green_needs_no_red_high_break(values,minute):
    known,a=scan(values)
    assert known==OPEN+timedelta(minutes=minute)
    assert a['initial_rule']=='first_green_after_activation' and a['confirmation_level'] is None
    assert a['opposite_candle'] is None and a['stock_confirmation_required'] is False
    assert scan(values,asof=known-timedelta(seconds=1))[0] is None
    assert scan(values,version=2)[0] is None


def test_activation_and_trend_must_precede_or_share_first_green():
    # A green candle before activation cannot be reused after a later red low touch.
    assert scan([(1060,1065,1059,1064),(1064,1065,900,901)])[0] is None
    at,a=scan([(905,910,900,909)])
    assert at==OPEN+timedelta(minutes=1) and a['activation_reason']=='previous_day_low_touch'
    at,a=scan([(1045,1050,1040,1049)])
    assert at==OPEN+timedelta(minutes=1) and a['activation_reason']=='first_minute_sweeps_latest_two_prior_lows'
    p,rows=prior()
    for b in rows[-25:]:b.open-=100;b.close-=100;b.low-=100;b.high-=100
    assert scan([(960,970,955,965)],history=rows)[0] is None
    assert scan([(960,970,950,955)]*5+[(955,960,950,956)])[0] is None


@pytest.mark.parametrize('engine',['nifty50','stock_options'])
@pytest.mark.parametrize('mode',['paper','live'])
@pytest.mark.parametrize('first_green',[True,False])
@pytest.mark.parametrize('lower_lows',[False,True])
def test_direct_entry_bypasses_stock_confirmation_for_this_setup_only(tmp_path,monkeypatch,engine,mode,first_green,lower_lows):
    c,u,s=fixture();s.engine=engine;s.entry_setups=[KEY];s.entry_trigger='stock_confirmation'
    s.nifty=stock_defaults('nifty50').nifty;s.nifty.bias_rule_version=1;s.nifty.exit_time='09:40'
    p,rows=prior()
    if lower_lows:rows[-8].low=900
    c.update(previous_nifty=p,nifty_daily=[p],previous_nifty_minutes=rows)
    values=[(960,970,955,965)] if first_green else [(960,980,950,955),(955,960,954,958)]
    c['nifty']=today(values);last=len(values)
    c['nifty'] += [c['nifty'][-1].model_copy(update={'timestamp':OPEN+timedelta(minutes=i)}) for i in range(last,26)]
    # INFY candles are dojis: the general stock breakout rule cannot confirm.
    assert all(b.close==b.open for b in c['stocks']['INFY'])
    if engine=='stock_options':
        import app.stock_option_execution as module
        monkeypatch.setattr(module,'option_master',lambda b:contracts())
        c['option_provider']=lambda *a:(contracts()[0],[Bar(timestamp=b.timestamp,open=5,high=5,low=5,close=5) for b in c['stocks']['INFY']])
    result=replay_day(c,OPEN.date(),s);trade=result['trades'][0];known=OPEN+timedelta(minutes=last)
    assert trade['entry_time']==(known+timedelta(seconds=1)).isoformat()
    assert trade['stock_confirmation']['rule']=='nifty_first_green'
    if lower_lows:
        ctx=trade['nifty_confirmation']['previous_session_context']
        assert ctx['higher_lows'] is False and ctx['higher_lows_required'] is False and ctx['uptrend'] is True
    at=[known];b=OptionsBroker(lambda:at[0]) if engine=='stock_options' else Broker()
    store=Store(tmp_path);store.put('stock_universe','u',u)
    ex=StockExecutor(store,lambda:b,lambda:at[0],lambda *a:Market(c,lambda:at[0]))
    r=ex.arm(StockStartRequest(settings=s,universe_id='u',mode=mode,live_confirmation='LIVE'))
    ex.step(r);assert not r['current']
    at[0]+=timedelta(seconds=1);ex.step(r)
    assert r['current']['entry_time']==trade['entry_time']
    assert r['current']['stock_confirmation']['rule']=='nifty_first_green'
    assert len(b.sent)==(mode=='live')


def test_saved_version_two_keeps_breakout_requirement():
    s=stock_defaults('nifty50');payload=s.model_dump();payload['early_low_rule_version']=2
    assert StockSettings.from_snapshot(payload).early_low_rule_version==2
    payload.pop('early_low_rule_version');assert StockSettings.from_snapshot(payload).early_low_rule_version==1
