from datetime import timedelta
import pytest
from app.nifty_buy_backtest import run
from app.nifty_buy_range import SessionOptions
from app.stock_data import StockData
from app.store import Store
from test_option_range import History, MON, FRI, MINUTE, stamp, masters
from test_nifty_sweep_premium import second_gap_setup


def fixture(tmp_path):
    d,s=second_gap_setup(False)
    for bar in d.spot:
        bar.timestamp=bar.timestamp.replace(year=MON.year,month=MON.month,day=MON.day)
    for i,bar in enumerate(d.daily):
        bar.timestamp=stamp(FRI)-timedelta(days=len(d.daily)-1-i)
    d.options=[]
    d.spot.append(d.spot[-1].model_copy(update=dict(timestamp=d.spot[-1].timestamp+MINUTE,
                  open=25060,high=25220,low=25057,close=25211)))
    data=StockData(Store(tmp_path))
    contracts=SessionOptions(data,History,MON,FRI,d.spot,lambda:False)
    def add(i,lo=85):
        bar=d.spot[i].model_copy(update=dict(open=100,low=lo,high=200,close=180))
        contracts.bars[bar.timestamp,24900,'CE']=bar
    return d,s,contracts,add


def test_delay_fixes_fill_not_strike_or_signal(tmp_path,masters):
    d,s,c,add=fixture(tmp_path)
    s.stop_mode='premium'
    add(3)
    day=run(d,s,contracts=c,allow_entry_delay=True)['sessions'][0]
    t,=day['trades']
    assert day['reason']=='target' and t['strike']==24900
    assert t['scheduled_entry_time'].endswith('09:17:01+05:30')
    assert t['entry_time'].endswith('09:18:01+05:30')
    assert t['underlying_entry']==25060 and t['initial_stop']==70 and t['target']==25210
    assert t['risk_per_lot']==1950 and t['lots']==1 and t['sizing_stop']==70 and 'sizing_proxy' not in t
    assert len(t['entry_missing_minutes'])==1 and not c.missing
    add(3,5)
    assert run(d,s,contracts=c,allow_entry_delay=True)['sessions'][0]['trades'][0]['exit']==70
    s.risk_per_trade=1900
    rejected=run(d,s,contracts=c,allow_entry_delay=True)['sessions'][0]
    assert not rejected['trades'] and 'above the per-trade budget' in rejected['reason']


def test_delay_reuses_verified_risk_minute(tmp_path,masters):
    d,s,c,add=fixture(tmp_path)
    add(1,90)
    add(3,95)
    t,=run(d,s,contracts=c,allow_entry_delay=True)['sessions'][0]['trades']
    assert t['entry_delay_minutes']==1 and t['sizing_stop']==88 and 'sizing_proxy' not in t


@pytest.mark.parametrize('case',['strict','swing_stop','missing_next','late','missing_sizing_only'])
def test_unsupported_data_gaps_stay_incomplete(tmp_path,masters,case):
    d,s,c,add=fixture(tmp_path)
    if case!='missing_next':add(3)
    if case=='late':s.nifty.exit_time='09:18'
    if case=='swing_stop':s.stop_mode='swing_premium'
    if case=='missing_sizing_only':add(2)
    day=run(d,s,contracts=c,allow_entry_delay=case!='strict')['sessions'][0]
    assert day['status']=='incomplete' and day['pnl'] is None
