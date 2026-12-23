from datetime import timedelta
import pytest
import httpx
from app.models import Bar
from app.stock_models import StockSettings
from app.stock_strategy import risk_plan
from app.stock_backtest import simulate_trade
from app.stock_broker import StockBroker
from app.dhan import BrokerError
from test_stocks import START, live_env


def replay_fixture(side=1):
    s=StockSettings(slippage_bps=0);s.nifty.exit_time='09:34'
    known=START.replace(minute=30)
    def bar(minute,op,hi,lo,cl):
        if side==-1:op,hi,lo,cl=2000-op,2000-lo,2000-hi,2000-cl
        return Bar(timestamp=known+timedelta(minutes=minute),open=op,high=hi,low=lo,close=cl)
    rows=[bar(0,1000,1013,999,1010),bar(1,1010,1014,1005,1012),
          bar(2,1012,1013,999,1001),bar(3,1001,1002,999,1000),bar(4,1000,1001,999,1000)]
    selected=dict(symbol='TEST',security_id='1',tick_size=.05)
    confirmation=dict(candle=rows[0].model_dump(mode='json'))
    return dict(stocks={'TEST':rows}),selected,confirmation,known,'bullish' if side==1 else 'bearish',s


@pytest.mark.parametrize('side,stop,target,trigger',[(1,993,1018,1014),(-1,1007,982,986)])
def test_percentage_levels_size_and_breakeven_reversal(side,stop,target,trigger):
    args=replay_fixture(side);s=args[-1]
    p=risk_plan(1000,side,args[0]['stocks']['TEST'][0],.05,s)
    assert (p['stop'],p['target'],p['cost_sl_trigger'])==(stop,target,trigger)
    assert p['planned_risk']<=s.risk_per_trade and p['position_value']<=s.position_value_cap
    trade=simulate_trade(*args)
    assert trade['reason']=='cost_sl' and trade['exit']==1000 and trade['initial_stop']==stop
    assert trade['stop']==1000 and trade['cost_sl_active']
    assert trade['gross_pnl']==0 and trade['pnl']<0  # Entry-price stop does not recover trading fees.
    assert not trade['intraday_curve'][0]['cost_sl_active']
    assert trade['intraday_curve'][1]['cost_sl_active']


@pytest.mark.parametrize('side',[1,-1])
def test_percentage_ambiguous_candle_stop_priority(side):
    args=replay_fixture(side);bar=args[0]['stocks']['TEST'][0]
    bar.high=1019 if side==1 else 1001;bar.low=999 if side==1 else 981
    trade=simulate_trade(*args)
    assert trade['reason']=='cost_sl' and trade['cost_sl_ambiguous_bar']
    if side==1:bar.low=992
    else:bar.high=1008
    trade=simulate_trade(*args)
    assert trade['reason']=='stop' and not trade['cost_sl_active']


@pytest.mark.parametrize('side',[1,-1])
def test_cost_sl_gap_and_disabled(side):
    args=replay_fixture(side);bar=args[0]['stocks']['TEST'][2]
    bar.open=995 if side==1 else 1005;bar.high=996 if side==1 else 1006
    bar.low=994 if side==1 else 1004;bar.close=bar.open
    trade=simulate_trade(*args)
    assert trade['reason']=='cost_sl_gap' and trade['exit']==bar.open
    args[-1].cost_sl_enabled=False
    trade=simulate_trade(*args)
    assert trade['reason']=='square_off' and not trade['cost_sl_active']


@pytest.mark.parametrize('side',[1,-1])
def test_target_before_cost_sl_trigger_exits_without_arming(side):
    args=replay_fixture(side);args[-1].target_pct=1
    trade=simulate_trade(*args)
    assert trade['reason']=='target' and not trade['cost_sl_active']


def test_new_defaults_and_legacy_snapshot_preservation():
    s=StockSettings();assert s.risk_mode=='percentage' and s.stop_loss_pct==.7 and s.target_pct==1.8
    assert s.cost_sl_enabled and s.cost_sl_trigger_r==2
    old=s.model_dump();old.pop('risk_mode');old.pop('cost_sl_enabled')
    old=StockSettings.from_snapshot(old)
    assert old.risk_mode=='candle' and not old.cost_sl_enabled
    for key,value in [('stop_loss_pct',0),('target_pct',100),('cost_sl_trigger_r',0)]:
        with pytest.raises(ValueError):StockSettings(**{key:value})


def percentage_live(tmp_path,mode='live',side=1):
    ex,r,b,at,c,_=live_env(tmp_path,mode)
    s=StockSettings();s.nifty.exit_time='09:40';s.nifty.entry_time='09:25'
    r['settings']=s.model_dump(mode='json');at[0]+=timedelta(seconds=1);ex.step(r)
    t=r['current'];changes=[]
    if side==-1:
        t.update(risk_plan(t['entry'],-1,Bar.model_validate(t['stock_confirmation']['candle']),t['tick_size'],s),side=-1)
        if mode=='paper':
            t['qty']=-t['quantity'];t['cash']=t['quantity']*t['entry']-t['fees']
    if mode=='live':
        quantity=t['quantity'];b.net=quantity
        b.tradebook=[dict(orderId='1',exchangeTradeId='entry',securityId='100',exchangeSegment='NSE_EQ',productType='INTRADAY',transactionType='BUY' if side==1 else 'SELL',tradedQuantity=quantity,tradedPrice=102)]
        b.net=side*quantity;b.super[0]['transactionType']='BUY' if side==1 else 'SELL'
        b.super[0]['orderStatus']='TRADED';b.book[0]['orderStatus']='TRADED'
        for leg in b.super[0]['legDetails']:leg['price']=t['stop' if leg['legName']=='STOP_LOSS_LEG' else 'target']
        def amend(field,value):
            changes.append((field,value))
            leg=next(l for l in b.super[0]['legDetails'] if l['legName']==('STOP_LOSS_LEG' if field=='stop' else 'TARGET_LEG'))
            leg['price']=value
            return dict(orderId='1',orderStatus='TRANSIT')
        b.super_stop=lambda oid,value:amend('stop',value)
        b.super_target=lambda oid,value:amend('target',value)
        for _ in range(4):ex.step(r)
        assert t['target_adjusted'] and t['entry']==102
        assert t['initial_stop']==(101.3 if side==1 else 102.7) and t['target']==(103.85 if side==1 else 100.15)
    market=ex.markets[r['id']]
    price=[(t['cost_sl_trigger']+t['target'])/2]
    market.quote=lambda sid:dict(ltp=price[0],bid=price[0],ask=price[0]+.01,time=at[0].isoformat(),received_at=at[0].isoformat())
    return ex,r,b,at,t,price,changes


@pytest.mark.parametrize('side',[1,-1])
def test_live_cost_sl_waits_for_book_confirmation_and_never_loosens(tmp_path,side):
    ex,r,b,at,t,price,changes=percentage_live(tmp_path,side=side)
    original=t['stop'];ex.step(r)
    assert t['stop']==original and not t['cost_sl_active'] and t['protection_pending']['purpose']=='cost_sl'
    ex.step(r)
    assert t['cost_sl_active'] and t['stop']==102 and not t.get('protection_pending')
    count=len(changes);price[0]=102+side*.5;ex.step(r)
    assert t['stop']==102 and len(changes)==count


def test_uncertain_stop_change_not_repeated_and_not_claimed_active(tmp_path):
    ex,r,b,at,t,price,changes=percentage_live(tmp_path)
    calls=[]
    def fail(oid,value):calls.append(value);raise BrokerError('Connection failed')
    b.super_stop=fail
    with pytest.raises(BrokerError):ex.step(r)
    ex.step(r)
    assert len(calls)==1 and not t['cost_sl_active'] and t['stop']==t['initial_stop']
    at[0]+=timedelta(seconds=16)
    with pytest.raises(BrokerError,match='unconfirmed'):ex.step(r)
    assert len(calls)==1


@pytest.mark.parametrize('side',[1,-1])
def test_paper_cost_sl_then_reversal(tmp_path,side):
    ex,r,b,at,t,price,changes=percentage_live(tmp_path,'paper',side);ex.step(r)
    assert t['cost_sl_active']
    price[0]=t['cost_sl_stop']-side*.05;at[0]+=timedelta(seconds=1);ex.step(r)
    assert r['current'] is None and r['trades'][0]['reason']=='cost_sl' and not b.sent


def test_stop_modification_broker_payload(tmp_path):
    requests=[]
    def handler(req):requests.append(req);return httpx.Response(200,json={'orderId':'123','orderStatus':'TRANSIT'})
    b=StockBroker(dict(client_id='test',access_token='test'),tmp_path,transport=httpx.MockTransport(handler))
    b.super_stop('123',1000)
    import json
    body=json.loads(requests[0].content)
    assert requests[0].method=='PUT' and requests[0].url.path=='/v2/super/orders/123'
    assert body['legName']=='STOP_LOSS_LEG' and body['stopLossPrice']==1000 and body['trailingJump']==0
