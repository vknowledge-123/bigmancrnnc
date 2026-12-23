from datetime import timedelta
import pytest
from pydantic import ValidationError
from app.stock_models import StockSettings,StockStartRequest,ENTRY_SETUPS,stock_defaults
from app.nifty_bias import first_entry
from app.stock_backtest import replay_day
from app.stock_execution import StockExecutor
from app.store import Store
from test_opening_stock_signals import bars,daily,OPEN
from test_nifty50 import fixture
from test_stocks import Market,Broker,START


def scan(rows,bear,keys):
    return first_entry(rows,daily(bear),OPEN.date(),stock_defaults('nifty50').nifty,
        asof=rows[-1].timestamp+timedelta(minutes=1),allowed_setups=keys)


@pytest.mark.parametrize('bear',[False,True])
@pytest.mark.parametrize('kind',['second','retracement'])
def test_only_selected_special_setup_can_confirm(bear,kind):
    values=([(125,130,115,120),(120,121,119,120.5)] if kind=='second'
        else [(120,130,115,125),(125,126,121,122),(122,124,122,123)])
    if bear:values[-1]=(120,132,119,131)
    rows=bars(values,bear);key='gap_'+kind+('_bearish' if bear else '_bullish')
    known,audit=scan(rows,bear,[key])
    assert known is not None and audit['entry_setup']==key
    others=[k for k in ENTRY_SETUPS if k!=key]
    if bear and kind=='second':
        # The full-session green-low break also covers the second bar.
        assert scan(rows,bear,others)[1]['entry_setup']=='gap_retracement_bearish'
        others.remove('gap_retracement_bearish')
    assert scan(rows,bear,others)[0] is None
    assert scan(rows,bear,[])[1]['stage']=='setups_disabled'


def test_early_rejection_is_individually_gated():
    rows=bars([(107,110,106,109),(109,109.5,104,105)])
    assert scan(rows,True,['early_high_rejection'])[1]['entry_setup']=='early_high_rejection'
    assert scan(rows,True,[k for k in ENTRY_SETUPS if k!='early_high_rejection'])[0] is None


@pytest.mark.parametrize('gap',[False,True])
@pytest.mark.parametrize('bear',[False,True])
def test_normal_signal_requires_its_own_toggle(bear,gap):
    c,u,s=fixture(bear);refs=c.get('nifty_daily',[c['previous_nifty']])
    if gap:
        shift=1000 if bear else -1000
        refs=[b.model_copy(update={k:getattr(b,k)+shift for k in ['open','high','low','close']}) for b in refs]
    args=(c['nifty'],refs,START.date(),s.nifty)
    known,a=first_entry(*args,allowed_setups=list(ENTRY_SETUPS)[:4])
    assert known is not None
    key=a['entry_setup']
    assert key==('gap_anchor_' if gap else 'sweep_')+('bearish' if bear else 'bullish')
    assert first_entry(*args,allowed_setups=[key])[0]==known
    assert first_entry(*args,allowed_setups=[])[0] is None
    # Wrong direction and wrong setup family cannot provide an alternative entry.
    assert first_entry(*args,allowed_setups=[k for k in list(ENTRY_SETUPS)[:4] if k!=key])[0] is None


@pytest.mark.parametrize('mode',['paper','live'])
@pytest.mark.parametrize('engine',['nifty50','stock_options'])
def test_all_off_blocks_replay_and_live_orders(tmp_path,mode,engine):
    c,u,s=fixture();s.engine=engine;s.entry_setups=[]
    replay=replay_day(c,START.date(),s)
    assert not replay['trades'] and replay['reason']=='All Nifty entry setups are disabled'
    store=Store(tmp_path);store.put('stock_universe','u',u)
    now=START+timedelta(minutes=5,seconds=1);b=Broker()
    ex=StockExecutor(store,lambda:b,lambda:now,lambda *args:Market(c,lambda:now))
    session=ex.arm(StockStartRequest(universe_id='u',settings=s,mode=mode,live_confirmation='LIVE'))
    ex.step(session)
    assert not session.get('current') and not b.sent
    assert session['nifty_confirmation']['stage']=='setups_disabled'


def test_setup_validation_and_legacy_snapshot_defaults():
    for value in [['typo'],['sweep_bullish','sweep_bullish']]:
        with pytest.raises(ValidationError):StockSettings(entry_setups=value)
    legacy=StockSettings.from_snapshot({'engine':'nifty50'})
    assert set(legacy.enabled_entry_setups())==set(list(ENTRY_SETUPS)[:4])
    assert len(stock_defaults('nifty50').enabled_entry_setups())==10
    saved=StockSettings(entry_setups=['gap_second_bearish']).model_dump(mode='json')
    assert StockSettings.from_snapshot(saved).enabled_entry_setups()==['gap_second_bearish']
    assert StockSettings(entry_setups=[]).enabled_entry_setups()==[]
