"""Service boundaries with a temporary journal and simulated broker only."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.dhan import BrokerError, bars
from app.backtest import run_backtest
from app.history import demo_dataset
from app.main import create_app
from app.models import BacktestRequest
from app.stock_market import StockMarket
from app.store import Store
from test_api_dhan import client
from test_stocks import live_env
from test_nifty_signals import OPEN, candle


def test_demo_covers_every_session_with_the_default_strategy(client):
    c,_=client
    dataset=demo_dataset()
    settings=c.get('/api/state').json()['settings']
    req=BacktestRequest(dataset_id='demo',settings=settings,start_date=dataset.spot[0].timestamp.date(),
                        end_date=dataset.spot[-1].timestamp.date())
    result=run_backtest(dataset,req)
    assert len(dataset.spot)==375*3
    assert len(result['days'])==3 and result['metrics']['incomplete']==0


def test_second_instance_cannot_interrupt_owners_jobs(tmp_path):
    owner=Store(tmp_path)
    owner.acquire()
    try:
        owner.put('job','run',dict(status='running',processed=4))
        with pytest.raises(RuntimeError,match='Another trading process'):
            with TestClient(create_app(tmp_path)):
                pytest.fail('Should not start competing workers')
        assert owner.get('job','run')==dict(status='running',processed=4)
    finally:
        owner.release()


@pytest.mark.parametrize('prefix,kind,commands',[
    ('/api/stocks/sessions','stock_session','stock_command'),
    ('/api/sessions','session','command'),
])
def test_exit_survives_resume_click_and_live_status(client,prefix,kind,commands):
    c,app=client
    store=app.state.store
    store.put(kind,'active',dict(id='active',status='open',mode='live'))
    assert c.get('/api/state').json()['live_running'] is True
    assert c.post(prefix+'/active/exit',json={}).is_success
    pending=store.get(commands,'active')
    assert c.post(prefix+'/active/resume',json={}).status_code==400
    assert store.get(commands,'active')==pending and pending['action']=='exit'
    store.put(kind,'active',dict(id='active',status='recovery',mode='live',last_command=pending['id']))
    assert c.post(prefix+'/active/resume',json={}).is_success
    store.put(kind,'active',dict(id='active',status='closed',mode='live'))
    assert c.get('/api/state').json()['live_running'] is False


def test_cash_margin_latency_requires_fresh_quote(tmp_path):
    ex,r,b,at,_,s=live_env(tmp_path,'live')
    at[0]+=timedelta(seconds=1)
    def slow_check(*args):
        at[0]+=timedelta(seconds=s.quote_age_seconds+1)
    b.stock_margin=slow_check
    ex.step(r)
    assert not b.sent and r['current'] is None and 'stale' in r['message']
    b.stock_margin=lambda *args:None
    ex.step(r)
    assert len(b.sent)==1


def test_stock_session_rejects_changed_account(tmp_path):
    ex,r,b,at,_,_=live_env(tmp_path,'live')
    at[0]+=timedelta(seconds=1)
    b.account='other'
    with pytest.raises(BrokerError,match='another Dhan account'):
        ex.step(r)
    assert not b.sent


def test_completed_bracket_can_arrive_exit_first(tmp_path):
    ex,r,b,at,_,s=live_env(tmp_path,'live')
    at[0]+=timedelta(seconds=1)
    ex.step(r)
    t=r['current']
    entry=dict(orderId='1',exchangeTradeId='entry',securityId=t['security_id'],exchangeSegment='NSE_EQ',
               productType='INTRADAY',transactionType='BUY',tradedQuantity=t['quantity'],tradedPrice=102)
    b.tradebook=[dict(entry,orderId='2',transactionType='SELL',exchangeTradeId='exit',tradedPrice=104),entry]
    b.super[0]['orderStatus']=b.book[0]['orderStatus']='TRADED'
    ex.step(r)
    assert r['current'] is None and len(r['trades'])==1
    assert t['qty']==0 and t['reason']=='target' and len(t['fills'])==2


@pytest.mark.parametrize('field,value',[('tradedPrice','nan'),('tradedQuantity',1.5),
                                        ('transactionType','???'),('exchangeTradeId',None),('tradedQuantity',10**9)])
def test_invalid_fill_does_not_corrupt_live_inventory(tmp_path,field,value):
    ex,r,b,at,_,s=live_env(tmp_path,'live')
    at[0]+=timedelta(seconds=1)
    ex.step(r)
    fill=dict(orderId='1',exchangeTradeId='entry',securityId='100',exchangeSegment='NSE_EQ',
              productType='INTRADAY',transactionType='BUY',tradedQuantity=10,tradedPrice=102)
    fill[field]=value
    b.tradebook=[fill]
    with pytest.raises(BrokerError):
        ex.step(r)
    assert r['current']['qty']==0 and not r['current']['fills']
    assert ex.store.get('stock_session',r['id'])['current']['entry_qty']==0


def test_market_cache_never_promotes_partial_minute():
    prior=candle(-1440)
    broker=SimpleNamespace(daily=lambda *_:[prior],spot_history=lambda *_:[candle(0),candle(1)])
    market=StockMarket(broker,[],OPEN.date())
    try:
        market.thread.join(timeout=2)
        now=OPEN+timedelta(minutes=1,seconds=12)
        assert market.context(now)['nifty']==[candle(0)]
        broker.spot_history=lambda *_:[candle(0),candle(1,c=25002)]
        assert market.context(now+timedelta(minutes=1))['nifty'][-1].close==25002
    finally:
        market.close()


@pytest.mark.parametrize('bad',[dict(timestamp=None),dict(timestamp=['bad']),dict(close=None),
                                dict(high=[0]),dict(volume=[1,2])])
def test_bad_history_is_a_broker_error(bad):
    price=dict(timestamp=[OPEN.timestamp()],open=[100],high=[101],low=[99],close=[100])
    assert bars(dict(price,volume=[]))[0].volume==0
    with pytest.raises(BrokerError):
        bars(dict(price,**bad))
