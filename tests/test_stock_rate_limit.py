from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from app import dhan, stock_market
from app.dhan import BrokerError, Dhan, MarketRateLimit
from app.stock_data import StockData
from app.stock_execution import StockExecutor
from app.stock_models import StockStartRequest
from app.store import Store
from test_nifty50 import fixture
from test_stocks import START, Broker, context, live_env
from test_stock_options import option_env


@pytest.fixture
def clients(tmp_path, monkeypatch):
    clock = [0.]
    calls = []
    replies = []
    def wait(delay):
        clock[0] += delay
    def respond(req):
        calls.append((req.url.path, clock[0]))
        return replies.pop(0)
    monkeypatch.setattr(dhan, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=wait, time=lambda: clock[0]))
    a,b = [Dhan(dict(client_id='test',access_token='test'),tmp_path,httpx.MockTransport(respond)) for _ in range(2)]
    b.market_pacing = a.market_pacing
    yield a,b,calls,replies,wait
    a.http.close()
    b.http.close()


def read(client):
    return client.call('POST','/charts/intraday',{},'history')


@pytest.mark.parametrize('header',['3','Thu, 01 Jan 1970 00:00:03 GMT'])
def test_read_only_retry_after_and_shared_pacing(clients,header):
    a,b,calls,replies,_ = clients
    replies.extend([httpx.Response(429,headers={'Retry-After':header}),httpx.Response(200,json=[1]),httpx.Response(200,json=[2])])
    assert read(a)==[1] and read(b)==[2]
    assert [t for _,t in calls]==pytest.approx([0,3,3.3])


def test_persistent_limit_backs_off_across_clients_without_blocking_orders(clients):
    a,b,calls,replies,wait = clients
    replies.extend(httpx.Response(429) for _ in range(4))
    with pytest.raises(MarketRateLimit) as err:read(a)
    assert [t for _,t in calls]==[0,1,3,7]
    assert err.value.retry_after==8
    replies.append(httpx.Response(429))
    with pytest.raises(BrokerError,match='Reconcile') as order:
        a.call('POST','/orders',{})
    assert not isinstance(order.value,MarketRateLimit)
    assert len(calls)==5 and calls[-1][1]==7
    wait(8)
    replies.extend([httpx.Response(429,headers={'Retry-After':'30'}),httpx.Response(200,json=[3])])
    for client in [a,b]:
        with pytest.raises(MarketRateLimit,match='30s'):read(client)
    assert len(calls)==6
    wait(30)
    assert read(b)==[3]


def test_no_inline_replay_of_quotes_or_auth_errors(clients):
    a,b,calls,replies,_ = clients
    replies.extend([httpx.Response(429),httpx.Response(401)])
    for client in [a,b]:
        with pytest.raises(MarketRateLimit):
            client.call('POST','/marketfeed/quote',{},'quote')
    with pytest.raises(BrokerError,match='401'):read(b)
    assert len(calls)==2


@pytest.mark.parametrize('minute',[15,23])
def test_warmup_exact_cache_and_retry_only_affected_request(tmp_path,monkeypatch,minute):
    c=context()
    data=StockData(Store(tmp_path))
    prior=c['previous_nifty'].timestamp.date()
    data.chunk(f'v1:100:daily:{prior}:{prior}',lambda:[c['previous']['AAA']])
    data.chunk(f'v1:200:minute:{prior}:{prior}',lambda:[c['previous']['BBB']])
    assert list(data.cached_daily(prior))==['100']
    assert not data.cached_daily(START.date())
    b=Mock()
    b.daily.return_value=[c['previous_nifty']]
    b.equity_daily.side_effect=[MarketRateLimit('history',1),[c['previous']['BBB']]]
    b.equity_history.return_value=[]
    monkeypatch.setattr(stock_market,'EquityFeed',Mock())
    now=START.replace(minute=minute)
    market=stock_market.StockMarket(b,c['members'],now.date(),lambda:now,data.cached_daily)
    try:
        market.thread.join(4)
        assert market.ready and not market.error and '429' in market.last_throttle
        assert market.previous==c['previous']
        b.daily.assert_called_once()
        assert [call.args[0] for call in b.equity_daily.call_args_list]==['200','200']
        assert b.equity_history.call_count==(2 if minute==23 else 0)
        if minute==15:
            assert market.context(now) is None
            b.spot_history.assert_not_called()
    finally:market.close()


def one_pass(ex):
    ex.stop.clear()
    ex.stop.wait=lambda delay:ex.stop.set()
    ex.run()
    return ex.store.list('stock_session')[0]


def test_resume_rebuilds_failed_market_and_keeps_reason(tmp_path):
    ex,r,b,at,c,s=live_env(tmp_path)
    failed=Mock()
    failed.context.side_effect=BrokerError('Dhan HTTP 401')
    ex.markets[r['id']]=failed
    assert one_pass(ex)['status']=='recovery'
    ex.command(r['id'],'resume')
    resumed=one_pass(ex)
    failed.close.assert_called_once()
    assert resumed['status']!='recovery' and resumed['last_recovery_error']=='Dhan HTTP 401'
    assert any('401' in e.get('message','') for e in ex.store.events(r['id']))


def test_paper_option_quote_recovers_with_original_ranking_and_one_fill(tmp_path,monkeypatch):
    ex,r,b,at,c,s=option_env(tmp_path,monkeypatch)
    r['settings']['live_direction']='bullish'
    r['manual_signal_time']=at[0].replace(second=0).isoformat()
    ex.save(r)
    quotes=b.quotes
    b.quotes=Mock(side_effect=MarketRateLimit('quote',3))
    waiting=one_pass(ex)
    assert not waiting['current'] and waiting['setup']['selected']['symbol']=='INFY'
    at[0]+=timedelta(seconds=2)
    one_pass(ex)
    b.quotes.assert_called_once()
    at[0]+=timedelta(seconds=1)
    b.quotes=quotes
    entered=one_pass(ex)
    assert entered['status']=='open' and entered['current']['ranking_time']==r['manual_signal_time']
    assert 'market_retry_at' not in entered and not b.sent
    assert sum(e['event']=='stock_option_paper_fill' for e in ex.store.events(r['id']))==1


def test_expired_forced_option_entry_closes_during_cooldown_and_rearms_fresh(tmp_path):
    c,u,s=fixture()
    s.engine='stock_options'
    s.live_direction='bullish'
    at=[START.replace(minute=23,second=20)]
    store=Store(tmp_path)
    store.put('stock_universe','u',u)
    b=Broker()
    market=Mock()
    market.context.side_effect=MarketRateLimit('history',120)
    ex=StockExecutor(store,lambda:b,lambda:at[0],lambda *a:market)
    req=StockStartRequest(universe_id='u',settings=s)
    r=ex.arm(req)
    waiting=one_pass(ex)
    assert waiting['status']=='warming' and '429' in waiting['message']
    at[0]+=timedelta(seconds=1)
    one_pass(ex)
    market.context.assert_called_once()
    at[0]+=timedelta(seconds=s.entry_window_seconds)
    closed=one_pass(ex)
    assert closed['status']=='closed' and 'Missed forced' in closed['message'] and not b.sent
    assert any('429' in event.get('message','') for event in store.events(r['id']))
    fresh=ex.arm(req)
    assert fresh['manual_signal_time']==at[0].replace(second=0).isoformat()
    assert fresh['id']!=r['id'] and not fresh['current']


@pytest.mark.parametrize('mode,filled',[('paper',False),('live',False),('paper',True)])
def test_manual_exit_rearm_only_for_untraded_paper(tmp_path,mode,filled):
    ex,r,b,at,c,s=live_env(tmp_path,mode)
    if filled:r['trades']=[{'pnl':0}]
    ex.command(r['id'],'exit')
    ex.step(r)
    req=StockStartRequest(universe_id='u',mode=mode,settings=s,live_confirmation='LIVE')
    if mode=='paper' and not filled:
        assert ex.arm(req)['id']!=r['id']
    else:
        with pytest.raises(ValueError,match='daily limits'):ex.arm(req)
