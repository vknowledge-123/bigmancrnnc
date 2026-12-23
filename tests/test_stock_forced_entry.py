from datetime import timedelta
from copy import deepcopy
import pytest
from pydantic import ValidationError
from app.stock_models import StockSettings,StockStartRequest,stock_defaults
from app.stock_backtest import replay_day
from app.stock_execution import StockExecutor
from app.store import Store
from app.models import Bar
from test_stock_options import option_fixture,option_env
from test_stocks import START,Broker,Market
from test_nifty50 import fixture
from test_stock_reentry import candles


def settings_for(s,engine,bear):
    s.engine=engine;s.entry_setups=[];s.entry_trigger='stock_confirmation'
    s.backtest_direction='bearish' if bear else 'bullish';s.backtest_entry_time='09:30'
    s.cost_sl_enabled=False;s.nifty_cost_sl_enabled=False
    return s


@pytest.mark.parametrize('engine',['nifty50','stock_options'])
@pytest.mark.parametrize('bear',[False,True])
def test_scheduled_direction_bypasses_nifty_and_stock_pattern(engine,bear,monkeypatch):
    import app.stock_backtest as module
    c,selected,a,k,bias,s,rows,u=option_fixture(bear);settings_for(s,engine,bear)
    # No Nifty signal or prior trend history is needed; stock dojis cannot confirm.
    c['nifty']=[];c['previous_nifty'].close=c['previous_nifty'].open
    monkeypatch.setattr(module,'first_entry',lambda *a,**kw:pytest.fail('Forced entry must not scan Nifty'))
    r=replay_day(c,START.date(),s);t=r['trades'][0]
    assert len(r['trades'])==1 and t['symbol']=='INFY'
    assert t['entry_time'].endswith('09:30:01+05:30') and t['ranking_time'].endswith('09:30:00+05:30')
    assert t['nifty_confirmation']['ranking_candle'].endswith('09:29:00+05:30')
    assert t['bias']==bias and t['stock_confirmation']['rule']=='forced_direction'
    assert t['side']==(1 if engine=='stock_options' or not bear else -1)
    if engine=='stock_options':assert t['option_type']==('PE' if bear else 'CE')


def test_exact_ten_am_uses_completed_0959_rank():
    c,u,s=fixture();settings_for(s,'nifty50',False);s.backtest_entry_time='10:00';s.nifty.exit_time='10:10';s.max_holding_minutes=1
    for rows in c['stocks'].values():
        last=rows[-1]
        rows.extend(last.model_copy(update={'timestamp':last.timestamp+timedelta(minutes=i)}) for i in range(1,31))
    r=replay_day(c,START.date(),s);t=r['trades'][0]
    assert t['entry_time'].endswith('10:00:01+05:30')
    assert t['nifty_confirmation']['ranking_candle'].endswith('09:59:00+05:30')
    assert t['entry_price_bar_time'].endswith('10:00:00+05:30')


@pytest.mark.parametrize('engine',['nifty50','stock_options'])
@pytest.mark.parametrize('bear',[False,True])
@pytest.mark.parametrize('mode',['paper','live'])
def test_live_forced_direction_at_arm_time_and_no_duplicate(tmp_path,monkeypatch,engine,bear,mode):
    import app.stock_execution as module
    ex,r,b,at,c,s=option_env(tmp_path,monkeypatch,mode,bear)
    settings_for(s,engine,bear);s.live_direction=s.backtest_direction;s.backtest_direction='auto'
    r['engine']=engine;r['settings']=s.model_dump(mode='json');r['manual_signal_time']=at[0].replace(second=0).isoformat()
    if engine=='nifty50':b=Broker();ex.get_broker=lambda:b
    c['nifty']=[]
    monkeypatch.setattr(module,'first_entry',lambda *a,**kw:pytest.fail('Forced entry scanned Nifty'))
    at[0]=at[0].replace(second=0);ex.step(r);assert not r['current']
    at[0]+=timedelta(seconds=1);ex.step(r);t=r['current']
    assert t['bias']==s.live_direction and t['symbol']=='INFY' and t['stock_confirmation']['rule']=='forced_direction'
    if engine=='stock_options':assert t['option_type']==('PE' if bear else 'CE')
    monkeypatch.setattr(ex,'manage',lambda *a:None);ex.step(r)
    assert r['current'] is t and len(b.sent)==(mode=='live')


@pytest.mark.parametrize('mode',['paper','live'])
def test_arm_freezes_known_minute_and_live_still_needs_confirmation(tmp_path,mode):
    c,u,s=fixture();s.live_direction='bullish';at=[START.replace(minute=30,second=15)]
    b=Broker();store=Store(tmp_path);store.put('stock_universe','u',u)
    ex=StockExecutor(store,lambda:b,lambda:at[0],lambda *a:Market(c,lambda:at[0]))
    if mode=='live':
        with pytest.raises(ValueError,match='LIVE'):ex.arm(StockStartRequest(universe_id='u',mode=mode,settings=s))
    r=ex.arm(StockStartRequest(universe_id='u',mode=mode,settings=s,live_confirmation='LIVE'))
    assert r['manual_signal_time']==at[0].replace(second=0).isoformat() and not b.sent
    at[0]+=timedelta(minutes=2);ex.step(r);ex.step(r)
    assert not b.sent and r['current'] is None and r['status']=='closed' and 'Missed forced' in r['message']


def test_forced_backtest_never_uses_live_direction_and_vice_versa(tmp_path,monkeypatch):
    c,u,s=fixture();s.entry_setups=[];s.live_direction='bullish'
    assert replay_day(c,START.date(),s)['trades']==[]
    ex,r,b,at,c,s=option_env(tmp_path,monkeypatch)
    r['settings'].update(entry_setups=[],backtest_direction='bullish',backtest_entry_time='09:30')
    ex.step(r);assert r['current'] is None and not b.sent


def test_no_eligible_scheduled_stock_is_skipped_not_rescheduled():
    c,u,s=fixture();settings_for(s,'nifty50',True)
    r=replay_day(c,START.date(),s)
    assert not r['trades'] and len(r['attempts'])==1 and 'No eligible' in r['reason']


def test_budget_failure_does_not_move_scheduled_time():
    c,selected,a,k,bias,s,rows,u=option_fixture();settings_for(s,'stock_options',False);s.option_premium_budget=1
    r=replay_day(c,START.date(),s)
    assert not r['trades'] and len(r['attempts'])==1 and 'budget' in r['reason']


def test_forced_first_trade_preserves_stock_stop_reentry_rule():
    c,u,s=fixture();settings_for(s,'nifty50',False);candles(c)
    r=replay_day(c,START.date(),s)
    assert len(r['trades'])==2
    assert r['trades'][0]['entry_time'].endswith('09:30:01+05:30')
    assert r['trades'][1]['entry_time'].endswith('09:33:01+05:30')
    assert r['trades'][1]['stock_confirmation']['rule']=='same_stock_stop_reentry'
    assert all(t['symbol']=='INFY' for t in r['trades'])


@pytest.mark.parametrize('stamp',['09:15','15:15','25:00','10:00:00'])
def test_invalid_schedule_rejected(stamp):
    with pytest.raises(ValidationError):StockSettings(engine='nifty50',backtest_direction='bullish',backtest_entry_time=stamp)


def test_no_forced_direction_in_legacy_snapshots_or_original_engine():
    s=StockSettings.from_snapshot({});assert s.live_direction==s.backtest_direction=='auto'
    with pytest.raises(ValidationError):StockSettings(live_direction='bullish')
    with pytest.raises(ValidationError):StockSettings(engine='nifty50',live_direction='both')
