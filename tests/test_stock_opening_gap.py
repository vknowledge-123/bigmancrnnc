from datetime import timedelta
import pytest
from app.stock_strategy import ranking
from app.stock_models import StockSettings,StockStartRequest
from app.stock_backtest import replay_day
from app.stock_execution import StockExecutor
from app.store import Store
from test_nifty50 import fixture
from test_stocks import START,Market,Broker
from test_stock_options import OptionsBroker,contracts


@pytest.mark.parametrize('opening,allowed',[(102,True),(98,True),(102.00001,False),(97.99999,False),(150,False),(101,True)])
def test_gap_absolute_strict_boundary_and_intraday_changes(opening,allowed):
    c,u,s=fixture();known=START+timedelta(minutes=5)
    first=c['stocks']['INFY'][0];first.open=opening;first.high=max(first.high,opening);first.low=min(first.low,opening)
    _,rows=ranking(c,known,'bullish',s);r=next(x for x in rows if x['symbol']=='INFY')
    assert r['opening_gap_allowed']==allowed and r['session_open']==opening
    assert r['opening_gap_pct']==pytest.approx(opening-100)
    if not allowed:assert not r['eligible'] and 'Opening gap' in r['selection_reason']
    # Later price changes do not change the opening-gap calculation.
    bar=next(b for b in c['stocks']['INFY'] if b.timestamp==known-timedelta(minutes=1));bar.close=110;bar.high=111
    _,rows=ranking(c,known,'bullish',s)
    assert next(x for x in rows if x['symbol']=='INFY')['opening_gap_allowed']==allowed


def test_missing_open_fails_instead_of_using_later_candle():
    c,u,s=fixture();c['stocks']['INFY'].pop(0)
    with pytest.raises(ValueError,match='Missing opening candle'):ranking(c,START+timedelta(minutes=5),'bullish',s)
    assert StockSettings.from_snapshot({'engine':'nifty50'}).opening_gap_filter_version==0


@pytest.mark.parametrize('mode',['paper','live'])
@pytest.mark.parametrize('engine',['nifty50','stock_options'])
def test_excluded_leader_skipped_in_execution_and_replay(tmp_path,monkeypatch,mode,engine):
    c,u,s=fixture();s.engine=engine;known=START+timedelta(minutes=5)
    first=c['stocks']['INFY'][0];first.open=103;first.high=104
    for symbol,close in [('INFY',105),('TCS',104)]:
        bar=next(b for b in c['stocks'][symbol] if b.timestamp==known-timedelta(minutes=1))
        bar.close=close;bar.high=close+1
    selected,rows=ranking(c,known,'bullish',s)
    assert selected['symbol']=='TCS' and selected['rank']==2 and rows[0]['symbol']=='INFY'
    assert 'Opening gap' in rows[0]['selection_reason']
    if engine=='nifty50':assert replay_day(c,START.date(),s)['trades'][0]['symbol']=='TCS'
    else:
        import app.stock_option_execution as module
        monkeypatch.setattr(module,'option_master',lambda broker:[dict(r,symbol='TCS',underlying_security_id=selected['security_id']) for r in contracts()[:2]])
    store=Store(tmp_path);store.put('stock_universe','u',u);at=known+timedelta(seconds=1)
    b=OptionsBroker(lambda:at) if engine=='stock_options' else Broker()
    ex=StockExecutor(store,lambda:b,lambda:at,lambda *args:Market(c,lambda:at))
    session=ex.arm(StockStartRequest(universe_id='u',settings=s,mode=mode,live_confirmation='LIVE'));ex.step(session)
    assert session['current']['symbol']=='TCS' and session['current']['opening_gap_filter_version']==1
    assert len(b.sent)==(1 if mode=='live' else 0)
