from datetime import timedelta
import pytest
from app.models import Bar
from app.stock_models import StockSettings,StockStartRequest,stock_defaults
from app.nifty_bias import first_entry
from app.stock_backtest import replay_day
from app.stock_execution import StockExecutor
from app.store import Store
from test_opening_stock_signals import bars,daily,OPEN
from test_nifty50 import fixture
from test_stocks import Market,Broker
from test_stock_options import OptionsBroker,contracts

KEY='early_low_rejection'


def signal(rows,keys=None,asof=None,previous_red=False,scan_start=None):
    return first_entry(rows,daily(previous_red),OPEN.date(),stock_defaults('nifty50').nifty,
        asof=asof or rows[-1].timestamp+timedelta(minutes=1),
        scan_start=scan_start,allowed_setups=[KEY] if keys is None else keys)


@pytest.mark.parametrize('same_candle',[False,True])
def test_touch_then_break_latest_red_high(same_candle):
    rows=bars([(93,94,91 if same_candle else 90,92),(92,96,90 if same_candle else 91,95)])
    at,a=signal(rows)
    assert at==OPEN+timedelta(minutes=2)
    assert a['entry_setup']==KEY and a['bias']=='bullish'
    assert a['special_rule']=='early_previous_low_rejection'
    assert a['sweep_level']==90 and a['confirmation_level']==94
    assert a['sweep_candle']==rows[1 if same_candle else 0].timestamp.isoformat()
    assert a['entry_not_before'].endswith('09:17:01+05:30')
    assert signal(rows,asof=at-timedelta(seconds=1))[0] is None
    assert signal(rows,keys=[])[0] is None
    assert signal(rows,keys=['early_high_rejection'])[0] is None
    assert signal(rows,previous_red=True)[0] is None
    assert signal(rows,scan_start=OPEN+timedelta(minutes=3))[0] is None


def test_deadline_and_latest_red_high_strict():
    values=[(93,94,90,92)]+[(93,94,91,92)]*3+[(92,96,91,95)]
    assert signal(bars(values))[0]==OPEN+timedelta(minutes=5)
    assert signal(bars(values[:4]+[(93,94,91,92),values[-1]]))[0] is None
    # A more recent red candle replaces the older high.
    assert signal(bars([(93,94,90,92),(94,97,91,93),(93,96,92,95)]))[0] is None
    # Equality at red high, a doji, and no daily-low touch cannot confirm.
    assert signal(bars([(93,94,90,92),(92,95,91,94)]))[0] is None
    assert signal(bars([(93,94,90,92),(95,96,91,95)]))[0] is None
    assert signal(bars([(93,94,90.01,92),(92,96,91,95)]))[0] is None


def test_no_lookahead_and_missing_minutes_rejected():
    rows=bars([(93,94,90,92),(92,96,91,95)])
    future=rows[-1].model_copy(update={'timestamp':OPEN+timedelta(minutes=10),'close':93})
    assert signal(rows+[future])==signal(rows)
    with pytest.raises(ValueError,match='Missing Nifty minute'):
        signal([rows[0],future])


def test_new_setup_opt_in_and_snapshot_roundtrip():
    assert KEY not in stock_defaults('nifty50').enabled_entry_setups()
    assert KEY not in StockSettings.from_snapshot({'opening_setups_version':1}).enabled_entry_setups()
    s=StockSettings(entry_setups=[KEY])
    assert StockSettings.from_snapshot(s.model_dump()).enabled_entry_setups()==[KEY]


@pytest.mark.parametrize('mode',['paper','live'])
@pytest.mark.parametrize('engine',['nifty50','stock_options'])
def test_early_low_replay_matches_paper_and_live_submission(tmp_path,monkeypatch,mode,engine):
    c,u,s=fixture();s.engine=engine;s.entry_setups=[KEY];s.early_low_rule_version=1
    s.nifty=stock_defaults('nifty50').nifty;s.nifty.exit_time='09:40'
    c['nifty']=bars([(93,94,90,92),(92,96,91,95)])
    c['nifty_daily']=daily();c['previous_nifty']=c['nifty_daily'][-1]
    for i in range(2,25):c['nifty'].append(c['nifty'][1].model_copy(update={'timestamp':OPEN+timedelta(minutes=i)}))
    if engine=='stock_options':
        import app.stock_option_execution as module
        monkeypatch.setattr(module,'option_master',lambda b:contracts())
        c['option_provider']=lambda *args:(contracts()[0],[Bar(timestamp=b.timestamp,open=5,high=5,low=5,close=5) for b in c['stocks']['INFY']])
    day=replay_day(c,OPEN.date(),s);trade=day['trades'][0]
    assert trade['entry_time'].endswith('09:17:01+05:30')
    assert trade['nifty_confirmation']['entry_setup']==KEY and trade['side']==1
    store=Store(tmp_path);store.put('stock_universe','u',u)
    clock=[OPEN+timedelta(minutes=2)]
    broker=OptionsBroker(lambda:clock[0]) if engine=='stock_options' else Broker()
    ex=StockExecutor(store,lambda:broker,lambda:clock[0],lambda *args:Market(c,lambda:clock[0]))
    session=ex.arm(StockStartRequest(universe_id='u',settings=s,mode=mode,live_confirmation='LIVE'))
    ex.step(session);assert session.get('current') is None
    clock[0]+=timedelta(seconds=1);ex.step(session)
    current=session['current']
    assert current['symbol']==trade['symbol'] and current['side']==1
    assert current['nifty_confirmation']['entry_setup']==KEY
    if engine=='stock_options':assert current['option_type']=='CE'
    assert len(broker.sent)==(1 if mode=='live' else 0)
