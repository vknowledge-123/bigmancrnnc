from datetime import datetime,timedelta
import pytest
from app.models import Bar,IST
from app.stock_models import stock_defaults,StockSettings,StockStartRequest
from app.nifty_bias import first_entry
from app.opening_stock_signals import OpeningStockSignals
from app.stock_backtest import replay_day
from app.stock_execution import StockExecutor
from app.store import Store
from test_nifty50 import fixture
from test_stocks import Market,Broker,START

OPEN=START.replace(hour=9,minute=15)


def bars(values,bear=False):
    result=[]
    for i,(op,hi,lo,cl) in enumerate(values):
        if bear:op,hi,lo,cl=200-op,200-lo,200-hi,200-cl
        result.append(Bar(timestamp=OPEN+timedelta(minutes=i),open=op,high=hi,low=lo,close=cl))
    return result


def daily(bear=False):
    values=[(94,112,88,104),(95,110,90,105)]
    result=bars(values,bear)
    for i,b in enumerate(result):b.timestamp=OPEN.replace(hour=0)-timedelta(days=2-i)
    return result


def signal(rows,bear=False,asof=None,scan_start=None,enabled=True):
    s=stock_defaults('nifty50').nifty
    return first_entry(rows,daily(bear),OPEN.date(),s,asof=asof or rows[-1].timestamp+timedelta(minutes=1),scan_start=scan_start,opening_setups=enabled)


@pytest.mark.parametrize('bear',[False,True])
def test_gap_first_opposite_then_direction_candle_exception(bear):
    rows=bars([(125,130,115,120),(120,132,119,131) if bear else (120,121,119,120.5)],bear)
    at,a=signal(rows,bear)
    assert at==OPEN+timedelta(minutes=2) and a['special_rule']==('gap_down_green_low_break' if bear else 'gap_first_candle_colour_reversal')
    assert a['bias']==('bearish' if bear else 'bullish') and not a['retracement_required']
    assert a['entry_not_before']==(at+timedelta(seconds=1)).isoformat()
    assert signal(rows,bear,asof=at-timedelta(seconds=1))[0] is None
    assert signal(rows,bear,enabled=False)[0] is None


@pytest.mark.parametrize('bear',[False,True])
def test_gap_range_retracement_then_colour_confirmation(bear):
    rows=bars([(120,130,115,125),(125,126,121,122),(122,124,122,123)],bear)
    at,a=signal(rows,bear)
    if bear:
        assert at is None  # Colour alone is no longer sufficient.
        rows[-1].low=rows[-1].close=73
        at,a=signal(rows,bear)
        assert at==OPEN+timedelta(minutes=3) and a['confirmation_level']==74
        assert not a['retracement_required']
        return
    assert at==OPEN+timedelta(minutes=3) and a['special_rule']=='gap_first_candle_retracement'
    assert (a['retracement_zone_low'],a['retracement_zone_high'])==((77.5,79) if bear else (121,122.5))
    assert a['retest_known_at']==(OPEN+timedelta(minutes=2)).isoformat()
    # No requirement to break the opposite candle's extreme for this rule.
    assert signal(rows,bear,scan_start=OPEN+timedelta(minutes=4))[0] is None


@pytest.mark.parametrize('bear',[False,True])
def test_gap_touch_previous_extreme_or_no_zone_touch_does_not_qualify(bear):
    rows=bars([(125,130,110,120),(120,121,119,120.5)],bear)
    assert signal(rows,bear)[0] is None
    rows=bars([(120,130,115,125),(128,129,125,126),(126,129,125,128)],bear)
    assert signal(rows,bear)[0] is None


def test_early_high_touch_and_red_below_last_green_by_0925():
    rows=bars([(107,110,106,109),(109,109.5,104,105)])
    at,a=signal(rows,True)
    assert at==OPEN+timedelta(minutes=2) and a['special_rule']=='early_previous_high_rejection'
    assert a['confirmation_level']==106 and a['confirmation_deadline'].endswith('09:25:00+05:30')
    # Touch and close on the same red bar are ordered by its completed close.
    rows=bars([(107,109,106,108),(108,110,104,105)])
    assert signal(rows,True)[1]['special_rule']=='early_previous_high_rejection'


@pytest.mark.parametrize('opening',[110,110.05,112])
def test_early_high_rejection_blocks_open_at_or_above_previous_high_even_after_retest(opening):
    # Previous high is 110. Both a direct rejection and a later retest are invalid.
    rows=bars([(opening,114,109,113),(113,113,106,107),(107,110,106,109),(109,110,104,105)])
    known,_=first_entry(rows,daily(True),OPEN.date(),stock_defaults('nifty50').nifty,
        asof=OPEN+timedelta(minutes=4),allowed_setups=['early_high_rejection'])
    assert known is None


def test_early_high_rejection_allows_open_one_tick_below_previous_high():
    rows=bars([(109.95,112,109,111),(111,112,107,108)])
    known,audit=signal(rows,True)
    assert known==OPEN+timedelta(minutes=2)
    assert audit['entry_setup']=='early_high_rejection'
    assert audit['session_open']==109.95 and audit['sweep_level']==110


def test_early_rejection_deadline_and_latest_green_are_strict():
    values=[(107,110,106,109)]+[(107,109,106,108)]*3+[(108,109,104,105)]
    assert signal(bars(values),True)[0]==OPEN+timedelta(minutes=5)
    delayed=values[:4]+[(107,109,106,108),values[-1]]
    assert signal(bars(delayed),True)[0]==OPEN+timedelta(minutes=6)
    # First touch can itself come after 09:20. Last valid close is at 09:25.
    late=[(107,109,106,108)]*8+[values[0],values[-1]]
    deadline=OPEN+timedelta(minutes=10)
    assert signal(bars(late),True,asof=deadline-timedelta(seconds=1))[0] is None
    known,a=signal(bars(late),True)
    assert known==deadline and a['entry_not_before'].endswith('09:25:01+05:30')
    assert a['entry_setup']=='early_high_rejection'
    assert signal(bars(late[:-1]+[values[0],values[-1]]),True)[0] is None
    # Latest green low replaces an older higher low.
    rows=bars([(107,110,106,109),(105,109,103,108),(108,109,104,105)])
    assert signal(rows,True)[0] is None
    rows=bars([(107,109.9,106,109),(109,109.5,104,105)])
    assert signal(rows,True)[0] is None


def test_special_entry_ignores_future_candles_and_requires_contiguous_history():
    rows=bars([(125,130,115,120),(120,121,119,120.5)])
    expected=signal(rows)
    future=bars([(1,2,1,2)]*10)[-1]
    assert signal(rows+[future])==expected
    with pytest.raises(ValueError,match='Missing Nifty minute'):
        signal([rows[0],future])


@pytest.mark.parametrize('bear',[False,True])
@pytest.mark.parametrize('mode',['paper','live'])
def test_special_stock_replay_and_executor_enter_same_leader(tmp_path,bear,mode):
    c,u,s=fixture(bear);s.nifty=stock_defaults('nifty50').nifty;s.nifty.exit_time='09:40'
    c['nifty']=bars([(125,130,115,120),(120,132,119,131) if bear else (120,121,119,120.5)],bear)
    c['nifty_daily']=daily(bear);c['previous_nifty']=c['nifty_daily'][-1]
    # Enough subsequent Nifty history for the next-setup scan after square-off.
    last=c['nifty'][-1]
    for i in range(2,25):c['nifty'].append(last.model_copy(update={'timestamp':OPEN+timedelta(minutes=i)}))
    result=replay_day(c,OPEN.date(),s)
    trade=result['trades'][0]
    assert trade['entry_time'].endswith('09:17:01+05:30') and trade['symbol']=='INFY'
    store=Store(tmp_path);store.put('stock_universe','u',u);clock=[OPEN+timedelta(minutes=2)];b=Broker()
    ex=StockExecutor(store,lambda:b,lambda:clock[0],lambda *a:Market(c,lambda:clock[0]))
    r=ex.arm(StockStartRequest(universe_id='u',settings=s,mode=mode,live_confirmation='LIVE'))
    ex.step(r);assert r['current'] is None
    clock[0]+=timedelta(seconds=1);ex.step(r)
    assert r['current']['symbol']==trade['symbol'] and r['current']['side']==trade['side']
    assert r['current']['nifty_confirmation']['special_rule']==('gap_down_green_low_break' if bear else 'gap_first_candle_colour_reversal')
    assert len(b.sent)==(1 if mode=='live' else 0)


def test_saved_stock_snapshots_keep_original_patterns():
    assert StockSettings.from_snapshot({'engine':'nifty50'}).opening_setups_version==0
    assert stock_defaults('nifty50').opening_setups_version==1
