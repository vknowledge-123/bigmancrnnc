from datetime import timedelta
import pytest
from fastapi.testclient import TestClient
from app.models import Bar
from app.stock_models import StockSettings
from app.stock_backtest import simulate_trade
from test_stock_percentage_risk import replay_fixture
from test_stocks import live_env


@pytest.mark.parametrize('side',[1,-1])
def test_timed_backtest_uses_deadline_open_not_later_extremes(side):
    args=list(replay_fixture(side));s=args[-1];s.max_holding_minutes=2;s.cost_sl_enabled=False
    rows=args[0]['stocks']['TEST']
    for b in rows:b.open=b.close=1000;b.high=1001;b.low=999
    # Later extremes in the exit minute cannot determine the timed fill.
    rows[2].high=1100;rows[2].low=900
    trade=simulate_trade(*args)
    assert trade['reason']=='max_holding_time' and trade['exit']==1000
    assert trade['exit_time'].endswith('09:32:01+05:30')
    assert trade['holding_deadline']==trade['exit_time']
    assert trade['exit_price_bar_time'].endswith('09:32:00+05:30')
    assert trade['exit_time_model']=='target_time_minute_open_proxy'


@pytest.mark.parametrize('reason',['stop','target','square_off','daily_loss'])
def test_earlier_stock_exit_still_wins(reason):
    args=list(replay_fixture());s=args[-1];s.max_holding_minutes=3;s.cost_sl_enabled=False
    rows=args[0]['stocks']['TEST']
    for b in rows:b.open=b.close=1000;b.high=1001;b.low=999
    if reason=='stop':rows[0].low=990
    elif reason=='target':rows[0].high=1020
    elif reason=='square_off':s.nifty.exit_time='09:31'
    else:s.max_holding_minutes=1;s.daily_loss_limit=1
    assert simulate_trade(*args)['reason']==reason


def test_missing_deadline_candle_is_not_invented():
    args=list(replay_fixture());args[-1].max_holding_minutes=1
    args[0]['stocks']['TEST'].pop(1)
    with pytest.raises(ValueError,match='Missing stock position candle'):simulate_trade(*args)


def test_paper_timer_waits_until_deadline_and_fresh_quote(tmp_path):
    ex,r,b,at,c,s=live_env(tmp_path);s.max_holding_minutes=1;r['settings']=s.model_dump(mode='json')
    at[0]+=timedelta(seconds=1);ex.step(r);submitted=at[0];market=ex.markets[r['id']]
    at[0]=submitted+timedelta(seconds=59);ex.step(r);assert r['current'] and r['status']=='open'
    quote=market.quote;market.quote=lambda sid:None
    at[0]+=timedelta(seconds=1);ex.step(r)
    assert r['status']=='exiting' and r['current']['exit_reason']=='max_holding_time'
    market.quote=quote;ex.step(r)
    assert r['current'] is None and r['trades'][0]['reason']=='max_holding_time' and not b.sent


def test_live_timer_reconciles_brackets_before_single_exit(tmp_path):
    ex,r,b,at,c,s=live_env(tmp_path,'live');s.max_holding_minutes=1;r['settings']=s.model_dump(mode='json')
    at[0]+=timedelta(seconds=1);ex.step(r);t=r['current'];submitted=at[0]
    qty=t['quantity'];b.net=qty;b.super[0]['orderStatus']='TRADED';b.book[0]['orderStatus']='TRADED'
    b.tradebook=[dict(orderId='1',exchangeTradeId='fill',securityId='100',exchangeSegment='NSE_EQ',productType='INTRADAY',transactionType='BUY',tradedQuantity=qty,tradedPrice=102)]
    ex.step(r);at[0]=submitted+timedelta(seconds=59);ex.step(r);assert not b.cancelled
    at[0]+=timedelta(seconds=1);ex.markets[r['id']].quote=lambda sid:None
    ex.step(r);assert t['exit_reason']=='max_holding_time' and len(b.sent)==1 and b.cancelled
    ex.step(r);assert len(b.sent)==1  # Wait for both bracket cancellations.
    for leg in b.super[0]['legDetails']:leg['orderStatus']='CANCELLED'
    ex.step(r);assert len(b.sent)==2
    intent=t['exit_intent'];b.book.append(dict(orderId='4',correlationId=intent['correlation'],securityId='100',exchangeSegment='NSE_EQ',productType='INTRADAY',transactionType='SELL',orderStatus='PENDING'))
    ex.step(r);assert len(b.sent)==2 and t['holding_deadline']==(submitted+timedelta(minutes=1)).isoformat()


def test_defaults_legacy_snapshots_validation_and_api_persistence(tmp_path):
    assert StockSettings().max_holding_minutes==60
    assert StockSettings.from_snapshot({}).max_holding_minutes is None
    for invalid in (0,-1,376,1.5):
        with pytest.raises(ValueError):StockSettings(max_holding_minutes=invalid)
    from app.main import create_app
    app=create_app(tmp_path,start_worker=False)
    with TestClient(app) as c:
        c.headers['X-Condor-Request']='1';c.post('/api/login',json={'password':(tmp_path/'admin-password.txt').read_text()})
        for engine in ('stocks','nifty50'):
            settings=c.get('/api/stocks/state?engine='+engine).json()['settings']
            assert settings['max_holding_minutes']==60
            settings['max_holding_minutes']=45
            assert c.post('/api/stocks/settings',json=settings).status_code==200
            assert c.get('/api/stocks/state?engine='+engine).json()['settings']['max_holding_minutes']==45
