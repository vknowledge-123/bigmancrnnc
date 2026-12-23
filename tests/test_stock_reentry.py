from copy import deepcopy
from datetime import timedelta
import pytest
from app.models import Bar
from app.stock_models import StockSettings,StockStartRequest,stock_defaults
from app.stock_reentry import confirmation,window,bracket_exit_reason
from app.stock_backtest import replay_day
from app.stock_execution import StockExecutor
from app.store import Store
from app.price_action import MissingPatternData
from test_stocks import START,Market,Broker
from test_nifty50 import fixture
from test_stock_options import option_fixture,option_env


def candles(c,bear=False):
    # Entry 09:30:01; stop observed 09:31; fresh pair 09:31/32.
    for b in c['stocks']['INFY']:
        if b.timestamp.minute==30:b.low=100.5
        if b.timestamp.minute==31:b.open=102;b.high=102.2;b.low=101.4;b.close=101.5
        if b.timestamp.minute==32:b.open=101.5;b.high=102.4;b.low=101.4;b.close=102.3
    if bear:
        for b in c['stocks']['INFY']:
            b.open,b.high,b.low,b.close=200-b.open,200-b.low,200-b.high,200-b.close


@pytest.mark.parametrize('engine',['nifty50','stock_options'])
@pytest.mark.parametrize('bear',[False,True])
def test_replay_same_stock_after_stop_no_new_nifty_or_ranking(engine,bear,monkeypatch):
    from app import stock_backtest as module
    c,selected,a,k,bias,s,rows,u=option_fixture(False)
    s.engine=engine;s.max_trades=20;s.cost_sl_enabled=False
    candles(c,bear)
    if bear:
        base,_,_=fixture(True);c['nifty']=base['nifty'];c['previous_nifty']=base['previous_nifty']
    calls=[];original=module.first_entry
    def first(*a,**kw):calls.append(1);return original(*a,**kw)
    monkeypatch.setattr(module,'first_entry',first)
    # A different stock becoming leader after the first entry cannot replace INFY.
    for b in c['stocks']['TCS']:
        if b.timestamp.minute>=30:
            b.open=b.close=90 if bear else 110;b.low=b.close-.1;b.high=b.close+.1
    result=replay_day(c,START.date(),s)
    assert len(result['trades'])==2 and len(calls)==1
    one,two=result['trades']
    assert one['reason']=='stop' and two['symbol']==one['symbol']=='INFY'
    assert two['bias']==one['bias']==('bearish' if bear else 'bullish')
    assert two['entry_time'][11:19]=='09:33:01' and two['reentry']
    assert two['stock_confirmation']['opposite']['timestamp'][11:19]=='09:31:00'
    assert two['entry_time']>one['exit_time'] and result['reason']=='Trade limit'
    if engine=='stock_options':assert two['side']==1 and two['option_type']==('PE' if bear else 'CE')


@pytest.mark.parametrize('reason',['target','square_off','max_holding_time','manual_exit','daily_loss','broker_bracket_exit'])
@pytest.mark.parametrize('engine',['nifty50','stock_options'])
def test_non_stop_exit_ends_day(reason,engine,monkeypatch):
    from app import stock_backtest as module
    c,u,s=fixture();s.engine=engine
    monkeypatch.setattr(module,'simulate_trade',lambda *a:dict(pnl=1,reason=reason,entry_time=(START+timedelta(minutes=5,seconds=1)).isoformat(),exit_time=(START+timedelta(minutes=6)).isoformat(),bias='bullish'))
    r=replay_day(c,START.date(),s)
    assert len(r['trades'])==1 and 'did not exit through SL' in r['reason']


@pytest.mark.parametrize('reason',['stop','stop_gap','cost_sl','cost_sl_gap'])
def test_window_and_inclusive_boundary(reason):
    s=stock_defaults('nifty50');entry=START+timedelta(seconds=1);end=entry+timedelta(minutes=60)
    t=dict(entry_time=entry.isoformat(),exit_time=end.isoformat(),reason=reason)
    assert window([t],s,end)==(end,None)
    assert window([t],s,end+timedelta(microseconds=1))[0] is None
    t['exit_time']=(end+timedelta(seconds=1)).isoformat()
    assert 'SL occurred after' in window([t],s)[1]
    assert window([t,t],s)[0] is None


def test_confirmation_requires_fresh_closed_pair_and_plus_one_deadline():
    c,u,s=fixture();candles(c);after=START.replace(minute=31);end=START.replace(minute=33,second=1)
    rows=c['stocks']['INFY']
    assert confirmation(rows,START.date(),'bullish',after,end,s,end-timedelta(seconds=2))[0] is None
    k,a=confirmation(rows,START.date(),'bullish',after,end,s)
    assert k==end-timedelta(seconds=1)
    assert confirmation(rows,START.date(),'bullish',after,end-timedelta(microseconds=1),s)[0] is None
    # The first post-exit green cannot reuse a pre-exit red reference.
    assert confirmation(rows,START.date(),'bullish',after+timedelta(seconds=1),end,s)[0] is None
    missing=[b for b in rows if b.timestamp!=after]
    with pytest.raises(MissingPatternData):confirmation(missing,START.date(),'bullish',after,end,s)
    # Changing later prices does not alter an already-known signal.
    before=confirmation(rows,START.date(),'bullish',after,end,s)
    for b in rows:
        if b.timestamp>=k:b.close=1000
    assert confirmation(rows,START.date(),'bullish',after,end,s)==before


@pytest.mark.parametrize('mode',['paper','live'])
@pytest.mark.parametrize('engine',['nifty50','stock_options'])
@pytest.mark.parametrize('bear',[False,True])
def test_executor_retry_uses_same_stock_and_no_nifty_signal(tmp_path,monkeypatch,mode,engine,bear):
    from app import stock_execution as module
    ex,r,b,at,c,s=option_env(tmp_path,monkeypatch,mode,False)
    s.engine=engine;s.nifty_cost_sl_enabled=False;s.cost_sl_enabled=False;s.nifty.exit_time='15:15'
    r['settings']=s.model_dump(mode='json');r['engine']=engine
    if engine=='nifty50':
        b=Broker();ex.get_broker=lambda:b
    candles(c,bear)
    selected=dict(c['members'][0]);bias='bearish' if bear else 'bullish'
    first=dict(selected_stock=selected,symbol='INFY',bias=bias,reason='stop',pnl=-10,
        entry_time=START.replace(minute=30,second=1).isoformat(),exit_time=START.replace(minute=31).isoformat(),
        ranking_time=START.replace(minute=30).isoformat(),nifty_confirmation=dict(bias=bias))
    r['trades']=[first];r['realized']=-10
    monkeypatch.setattr(module,'first_entry',lambda *a,**kw:pytest.fail('Re-entry must not request Nifty signal'))
    at[0]=START.replace(minute=32,second=59);ex.step(r)
    assert not r['current'] and not b.sent
    at[0]=START.replace(minute=33);ex.step(r);assert not r['current']
    at[0]+=timedelta(seconds=1);ex.step(r)
    t=r['current'];assert t and t['symbol']=='INFY' and t['bias']==bias and t['reentry']
    assert t['stock_confirmation']['rule']=='same_stock_stop_reentry'
    assert t['reentry_deadline']==START.replace(hour=10,minute=30,second=1).isoformat()
    assert len(b.sent)==(mode=='live')
    # Current positions are always managed; no concurrent entry path is run.
    monkeypatch.setattr(ex,'manage',lambda *a:None)
    ex.step(r);assert r['current'] is t and len(b.sent)==(mode=='live')


@pytest.mark.parametrize('reason,late',[('target',False),('stop',True)])
def test_executor_blocks_target_and_expired_window_before_fetching(tmp_path,monkeypatch,reason,late):
    ex,r,b,at,c,s=option_env(tmp_path,monkeypatch)
    r['trades']=[dict(reason=reason,entry_time=START.isoformat(),exit_time=(START+timedelta(minutes=1)).isoformat())]
    if late:at[0]=START+timedelta(minutes=60,seconds=1);r['settings']['nifty']['exit_time']='15:15'
    ex.market_factory=lambda *a:pytest.fail('Closed session must not request market data')
    ex.step(r);assert r['status']=='closed' and not b.sent


def test_bracket_exit_requires_proven_stop_fill():
    t=dict(side=1,fills={'a':dict(order_id='3',side=-1)},bracket=[dict(orderId='3',legName='STOP_LOSS_LEG')])
    assert bracket_exit_reason(t)=='stop'
    t['cost_sl_active']=True;assert bracket_exit_reason(t)=='cost_sl'
    t['bracket'][0]['legName']='TARGET_LEG';assert bracket_exit_reason(t)=='target'
    t['bracket']=[];assert bracket_exit_reason(t)=='broker_bracket_exit'
    t['exit_reason']='manual_exit';assert bracket_exit_reason(t)=='manual_exit'


def test_legacy_snapshot_and_original_engine_keep_original_policy():
    s=stock_defaults('nifty50');assert s.same_stock_reentry()
    payload=s.model_dump();payload.pop('reentry_rule_version');payload['max_trades']=3
    old=StockSettings.from_snapshot(payload);assert not old.same_stock_reentry() and old.trade_limit()==3
    assert not stock_defaults('stocks').same_stock_reentry()
    assert StockSettings(engine='stock_options',max_trades=20).trade_limit()==2
    s.max_trades=1;assert window([{}],s)[0] is None


@pytest.mark.parametrize('engine',['nifty50','stock_options'])
def test_paper_first_fill_stop_then_second_fill(tmp_path,monkeypatch,engine):
    ex,r,b,at,c,s=option_env(tmp_path,monkeypatch)
    s.engine=engine;s.nifty_cost_sl_enabled=False;s.cost_sl_enabled=False
    r['settings']=s.model_dump(mode='json');r['engine']=engine
    if engine=='nifty50':b=Broker();ex.get_broker=lambda:b
    candles(c);ex.step(r);assert r['current'] and not r['trades']
    first=r['current'];assert first['selected_stock']['symbol']=='INFY'
    market=ex.markets[r['id']];quote=market.quote
    market.quote=lambda sid:dict(ltp=100,bid=100,ask=100,time=at[0].isoformat(),received_at=at[0].isoformat())
    at[0]=START.replace(minute=31);ex.step(r)
    assert r['current'] is None and len(r['trades'])==1 and r['trades'][0]['reason']=='stop'
    market.quote=quote;at[0]=START.replace(minute=33,second=1);ex.step(r)
    assert r['current'] and r['current']['reentry'] and r['current']['symbol']==first['symbol']
    market.quote=lambda sid:dict(ltp=100,bid=100,ask=100,time=at[0].isoformat(),received_at=at[0].isoformat())
    at[0]=START.replace(minute=34);ex.step(r);ex.step(r)
    assert len(r['trades'])==2 and r['current'] is None and r['status']=='closed'


@pytest.mark.parametrize('leg,expected',[('STOP_LOSS_LEG','stop'),('TARGET_LEG','target')])
def test_live_reconciled_cash_bracket_reason(tmp_path,leg,expected):
    c,u,s=fixture();at=[START.replace(minute=30,second=1)];b=Broker();store=Store(tmp_path)
    store.put('stock_universe','u',u)
    ex=StockExecutor(store,lambda:b,lambda:at[0],lambda *a:Market(c,lambda:at[0]))
    r=ex.arm(StockStartRequest(universe_id='u',settings=s,mode='live',live_confirmation='LIVE'));ex.step(r)
    t=r['current'];qty=t['quantity'];parent=b.super[0];parent['orderStatus']='TRADED';b.book[0]['orderStatus']='TRADED'
    for row in parent['legDetails']:row['orderStatus']='TRADED' if row['legName']==leg else 'CANCELLED'
    oid=next(row['orderId'] for row in parent['legDetails'] if row['legName']==leg)
    b.tradebook=[dict(orderId=order,exchangeTradeId=order,securityId='100',exchangeSegment='NSE_EQ',productType='INTRADAY',transactionType=side,tradedQuantity=qty,tradedPrice=price)
        for order,side,price in [('1','BUY',102),(oid,'SELL',101 if expected=='stop' else 104)]]
    at[0]=START.replace(minute=31);ex.step(r)
    assert not r['current'] and r['trades'][0]['reason']==expected
    ex.step(r)
    assert (r['status']=='closed')==(expected=='target') and len(b.sent)==1


@pytest.mark.parametrize('engine',['nifty50','stock_options'])
def test_live_reentry_deadline_rechecked_after_margin(tmp_path,monkeypatch,engine):
    ex,r,b,at,c,s=option_env(tmp_path,monkeypatch,'live')
    s.engine=engine;s.nifty.exit_time='15:15';s.nifty_cost_sl_enabled=False
    r['settings']=s.model_dump(mode='json');r['engine']=engine
    if engine=='nifty50':b=Broker();ex.get_broker=lambda:b
    c['stocks']['INFY'] += [
        Bar(timestamp=START.replace(hour=10,minute=28),open=102,high=102.2,low=101.4,close=101.5),
        Bar(timestamp=START.replace(hour=10,minute=29),open=101.5,high=102.4,low=101.4,close=102.3)]
    r['trades']=[dict(selected_stock=dict(c['members'][0]),bias='bullish',reason='stop',
        entry_time=START.replace(minute=30,second=1).isoformat(),exit_time=START.replace(hour=10,minute=28).isoformat(),
        ranking_time=START.replace(minute=30).isoformat(),nifty_confirmation=dict(bias='bullish'))]
    at[0]=START.replace(hour=10,minute=30,second=1)
    def margin(*args):at[0]+=timedelta(seconds=1)
    b.stock_margin=margin
    ex.step(r)
    assert not r['current'] and not b.sent
    ex.step(r);assert r['status']=='closed'
