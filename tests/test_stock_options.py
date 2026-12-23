from copy import deepcopy
from datetime import timedelta
import json
import pytest
import httpx
from fastapi.testclient import TestClient
from app.models import Bar
from app.stock_models import StockSettings,StockStartRequest,stock_defaults
from app.stock_options import select_atm,premium_plan,validate_archive,ArchivedOptionHistory,OptionHistory
from app.stock_backtest import simulate_trade,run_stock_backtest
from app.stock_data import StockData
from app.stock_execution import StockExecutor
from app.stock_broker import StockBroker
from app.store import Store
from app.dhan import BrokerError
from test_nifty50 import fixture
from test_stocks import START,Market,Broker
from test_stock_percentage_risk import replay_fixture,percentage_live


def contracts():
    return [dict(symbol='INFY',security_id=str(900+i),underlying_security_id='100',expiry='2026-11-30',
        strike=strike,option_type=kind,lot_size=10,tick_size=.05,instrument='OPTSTK',exchange_segment='NSE_FNO')
        for i,(strike,kind) in enumerate([(100,'CE'),(100,'PE'),(104,'CE'),(104,'PE')])]


def option_fixture(bear=False):
    c,u,s=fixture(bear);s.engine='stock_options';s.nifty_cost_sl_points=0;s.cost_sl_enabled=False
    known=START+timedelta(minutes=5);selected=c['members'][0]
    confirmation=dict(candle=c['stocks']['INFY'][14].model_dump(mode='json'))
    rows=[Bar(timestamp=b.timestamp,open=5,high=5.2,low=4.8,close=5) for b in c['stocks']['INFY']]
    def provider(selected,spot,at,bias):return select_atm(contracts(),selected,spot,at.date(),bias),rows
    c['option_provider']=provider
    return c,selected,confirmation,known,'bearish' if bear else 'bullish',s,rows,u


def test_atm_nearest_expiry_lower_tie_and_fixed_lot_budget():
    selected={'symbol':'INFY','security_id':'100'}
    rows=contracts()+[dict(contracts()[0],security_id='999',expiry='2026-12-31',strike=102)]
    c=select_atm(rows,selected,102,START.date(),'bullish')
    assert c['security_id']=='900' and c['strike']==100 and c['expiry']=='2026-11-30'
    assert select_atm(rows,selected,102,START.date(),'bearish')['option_type']=='PE'
    s=stock_defaults('stock_options');assert premium_plan(5,c,s)['quantity']==10
    s.option_premium_budget=20
    with pytest.raises(ValueError,match='budget'):premium_plan(5,c,s)
    with pytest.raises(ValueError,match='No exact'):select_atm(rows,selected,102,START.date(),'bullish','2026-11-01')
    with pytest.raises(ValueError,match='Ambiguous'):select_atm(rows+[rows[0]],selected,102,START.date(),'bullish')


@pytest.mark.parametrize('bear',[False,True])
def test_option_premium_does_not_trigger_underlying_target(bear):
    c,selected,confirmation,known,bias,s,rows,u=option_fixture(bear);s.max_holding_minutes=1
    next(b for b in rows if b.timestamp==known).close=8
    next(b for b in rows if b.timestamp==known).high=8
    t=simulate_trade(c,selected,confirmation,known,bias,s)
    assert t['reason']=='max_holding_time' and t['side']==1
    assert t['underlying_side']==(-1 if bear else 1)
    assert t['option_type']==('PE' if bear else 'CE')
    assert t['entry']==5 and t['underlying_entry']==(98 if bear else 102)


@pytest.mark.parametrize('bear',[False,True])
def test_underlying_target_can_exit_option_at_loss(bear):
    c,selected,confirmation,known,bias,s,rows,u=option_fixture(bear)
    bar=next(b for b in c['stocks']['INFY'] if b.timestamp==known)
    if bear:bar.low=95
    else:bar.high=105
    premium=next(b for b in rows if b.timestamp==known);premium.close=4;premium.low=4
    t=simulate_trade(c,selected,confirmation,known,bias,s)
    assert t['reason']=='target' and t['exit']==4 and t['pnl']<0
    assert t['exit_time_model']=='option_minute_close_at_underlying_exit'


def test_missing_fixed_option_candle_never_substitutes():
    args=option_fixture();c,selected,confirmation,known,bias,s,rows,u=args
    rows[:]=[b for b in rows if b.timestamp!=known]
    with pytest.raises(ValueError,match='entry-minute'):simulate_trade(c,selected,confirmation,known,bias,s)


@pytest.mark.parametrize('side',[1,-1])
def test_cash_nifty_60_points_cost_stop_is_directional(side):
    args=list(replay_fixture(side));c,sel,a,known,bias,s=args;s.nifty_cost_sl_enabled=True;s.nifty_cost_sl_points=60;s.cost_sl_enabled=False
    for b in c['stocks']['TEST']:b.open=b.close=1000;b.high=1002;b.low=998
    c['nifty']=[Bar(timestamp=known+timedelta(minutes=i),open=25000,high=25060 if side==1 and i==1 else 25059,
        low=24940 if side==-1 and i==1 else 24941,close=25000) for i in range(5)]
    t=simulate_trade(*args)
    assert t['reason']=='cost_sl' and t['cost_sl_source']=='nifty_points'
    assert t['exit_time'].endswith('09:32:00+05:30') and t['nifty_entry']==25000


class OptionsBroker(Broker):
    def __init__(self,clock):
        super().__init__();self.clock=clock;self.nifty=25000;self.premium=5;self.cancel_requests=[];self.sent=[]
    def quotes(self,ids=()):
        q=lambda price:dict(ltp=price,bid=price,ask=price+.01,time=self.clock().isoformat(),received_at=self.clock().isoformat())
        return {'13':q(self.nifty),**{str(sid):q(self.premium) for sid in ids}}
    def super_orders(self):raise AssertionError('Option entry must not use equity brackets')
    def positions(self):return [dict(securityId='900',exchangeSegment='NSE_FNO',productType='INTRADAY',netQty=self.net)]
    def stock_margin(self,*args):self.margin_args=args;return dict(required=100,available=100000)
    def submit(self,intent):
        self.sent.append(deepcopy(intent));self.book.append(dict(orderId='1',correlationId=intent['correlation'],securityId=intent['security_id'],exchangeSegment='NSE_FNO',productType='INTRADAY',transactionType='BUY',orderStatus='PENDING'))
        if self.uncertain:raise BrokerError('Connection failed')
        return dict(orderId='1')
    def cancel(self,oid):self.cancel_requests.append(oid)
    def stock_exit(self,intent):
        self.sent.append(deepcopy(intent));self.book.append(dict(orderId='4',correlationId=intent['correlation'],securityId=intent['security_id'],exchangeSegment='NSE_FNO',productType='INTRADAY',transactionType='SELL',orderStatus='PENDING'))
        return dict(orderId='4')


def option_env(tmp_path,monkeypatch,mode='paper',bear=False):
    import app.stock_option_execution as module
    monkeypatch.setattr(module,'option_master',lambda b:contracts())
    c,u,s=fixture(bear);s.engine='stock_options';s.nifty_cost_sl_enabled=True;s.nifty_cost_sl_points=60;s.cost_sl_enabled=False
    at=[START+timedelta(minutes=5,seconds=1)];b=OptionsBroker(lambda:at[0]);store=Store(tmp_path);store.put('stock_universe','u',u)
    ex=StockExecutor(store,lambda:b,lambda:at[0],lambda *a:Market(c,lambda:at[0]))
    r=ex.arm(StockStartRequest(universe_id='u',settings=s,mode=mode,live_confirmation='LIVE'))
    return ex,r,b,at,c,s


@pytest.mark.parametrize('enabled',[False,True])
@pytest.mark.parametrize('bear',[False,True])
def test_paper_option_nifty_cost_stop_and_underlying_reversal(tmp_path,monkeypatch,bear,enabled):
    ex,r,b,at,c,s=option_env(tmp_path,monkeypatch,bear=bear);r['settings']['nifty_cost_sl_enabled']=enabled;ex.step(r);t=r['current']
    assert t['side']==1 and t['option_type']==('PE' if bear else 'CE') and not b.sent
    market=ex.markets[r['id']];price=[102.2 if not bear else 101.8]
    market.quote=lambda sid:dict(ltp=price[0],bid=price[0]-.01,ask=price[0]+.01,time=at[0].isoformat(),received_at=at[0].isoformat())
    b.nifty=25000+(-59 if bear else 59);ex.step(r);assert not t['cost_sl_active']
    b.nifty+=-1 if bear else 1;ex.step(r)
    if not enabled:
        assert not t['cost_sl_active'] and t['nifty_entry'] is None
        return
    assert t['cost_sl_active'] and t['stop']==t['cost_sl_stop'] and t['cost_sl_source']=='nifty_points'
    b.premium=4.5;price[0]=102;ex.step(r)
    assert r['current'] is None and r['trades'][0]['reason']=='cost_sl' and r['trades'][0]['pnl']<0


def test_live_option_partial_entry_cancel_then_owned_exit_once(tmp_path,monkeypatch):
    ex,r,b,at,c,s=option_env(tmp_path,monkeypatch,'live');ex.step(r);t=r['current']
    b.net=5;b.tradebook=[dict(orderId='1',exchangeTradeId='a',securityId='900',exchangeSegment='NSE_FNO',productType='INTRADAY',transactionType='BUY',tradedQuantity=5,tradedPrice=5)]
    r['exit_requested']=True;ex.step(r);ex.step(r)
    assert t['qty']==5 and len(b.sent)==1 and b.cancel_requests==['1']
    b.book[0]['orderStatus']='CANCELLED';ex.step(r)
    assert len(b.sent)==2 and b.sent[-1]['quantity']==5 and b.sent[-1]['exchange_segment']=='NSE_FNO'
    ex.step(r);assert len(b.sent)==2
    b.tradebook.append(dict(orderId='4',exchangeTradeId='x',securityId='900',exchangeSegment='NSE_FNO',productType='INTRADAY',transactionType='SELL',tradedQuantity=5,tradedPrice=4.9));b.net=0;b.book[-1]['orderStatus']='TRADED'
    ex.step(r);assert r['current'] is None and len(r['trades'])==1


def test_uncertain_stock_option_entry_is_not_repeated(tmp_path,monkeypatch):
    ex,r,b,at,c,s=option_env(tmp_path,monkeypatch,'live');b.uncertain=True
    with pytest.raises(BrokerError):ex.step(r)
    ex.step(r);assert len(b.sent)==1


def test_fno_exit_adapter_payload(tmp_path):
    seen=[]
    b=StockBroker(dict(client_id='test',access_token='fake'),tmp_path,httpx.MockTransport(lambda req:(seen.append(json.loads(req.content)) or httpx.Response(200,json={'orderId':'x'}))))
    b.stock_exit(dict(correlation='x',side=1,security_id='900',quantity=10,exchange_segment='NSE_FNO'))
    assert seen[0]['exchangeSegment']=='NSE_FNO' and seen[0]['transactionType']=='SELL'
    b.http.close()


def test_archive_validation_and_underlying_identity():
    c,sel,a,known,bias,s,rows,u=option_fixture()
    raw=dict(catalog_complete=True,contracts=contracts(),candles=[dict(security_id='900',**b.model_dump(mode='json')) for b in rows])
    archive=validate_archive(json.dumps(raw));provider=ArchivedOptionHistory(archive,'2026-11-30')
    contract,history=provider(sel,102,known,bias);assert contract['security_id']=='900' and history==rows
    raw['catalog_complete']=False
    with pytest.raises(ValueError,match='catalog_complete'):validate_archive(json.dumps(raw))
    with pytest.raises(ValueError,match='No exact'):provider(dict(sel,security_id='other'),102,known,bias)


@pytest.mark.parametrize('bear',[False,True])
def test_option_replay_cost_sl_uses_nifty_not_premium(bear):
    c,sel,a,known,bias,s,rows,u=option_fixture(bear);s.nifty_cost_sl_enabled=True;s.nifty_cost_sl_points=60
    for bar in c['nifty']:
        if bar.timestamp==known:
            bar.open=bar.close=25000;bar.high=25060 if not bear else 25001;bar.low=24940 if bear else 24999
    trade=simulate_trade(c,sel,a,known,bias,s)
    assert trade['reason']=='cost_sl' and trade['cost_sl_source']=='nifty_points'
    assert trade['stop']==trade['underlying_entry'] and trade['stop']!=trade['entry']


@pytest.mark.parametrize('enabled',[False,True])
@pytest.mark.parametrize('mode',['paper','live'])
def test_cash_live_nifty_trigger_updates_only_after_broker_ack(tmp_path,mode,enabled):
    ex,r,b,at,t,price,changes=percentage_live(tmp_path,mode)
    settings=StockSettings.model_validate(r['settings']);settings.nifty_cost_sl_enabled=enabled;settings.nifty_cost_sl_points=60;settings.cost_sl_enabled=False;r['settings']=settings.model_dump(mode='json')
    t['nifty_entry']=25000;t['bias']='bullish';price[0]=102.2
    nifty=[25059]
    b.quotes=lambda: {'13':dict(ltp=nifty[0],time=at[0].isoformat(),received_at=at[0].isoformat())}
    ex.step(r);assert not t['cost_sl_active']
    nifty[0]=25060;ex.step(r)
    if not enabled:
        assert not t['cost_sl_active'] and ('stop',t['cost_sl_stop']) not in changes
        return
    if mode=='live':assert not t['cost_sl_active'];ex.step(r)
    assert t['cost_sl_active'] and t['stop']==t['cost_sl_stop'] and t['cost_sl_source']=='nifty_points'


def test_dhan_stock_option_history_is_exact_and_cached(tmp_path,monkeypatch):
    import app.stock_options as module
    monkeypatch.setattr(module,'option_master',lambda b:contracts())
    c,sel,a,known,bias,s,rows,u=option_fixture();data=StockData(Store(tmp_path));calls=[]
    class Historical:
        def call(self,method,path,payload,group):
            calls.append(payload)
            return dict(timestamp=[int(x.timestamp.timestamp()) for x in rows],open=[x.open for x in rows],high=[x.high for x in rows],low=[x.low for x in rows],close=[x.close for x in rows],volume=[0]*len(rows))
    provider=OptionHistory(data,Historical(),'2026-11-30')
    contract,bars=provider(sel,102,known,bias);provider(sel,102,known,bias)
    assert len(calls)==1 and calls[0]['instrument']=='OPTSTK' and calls[0]['securityId']=='900'
    assert bars==rows


def test_option_archive_api_backtest_csv_and_cash_settings_preserved(tmp_path):
    from app.main import create_app
    import time
    app=create_app(tmp_path,start_worker=False);store=app.state.store;data=app.state.stock_data
    c,sel,a,known,bias,s,rows,u=option_fixture();s.max_holding_minutes=1
    dataset=dict(name='Option fixture base',engine='nifty50',universe=u,universe_id='u',issues=[],status='complete',start=str(known.date()),end=str(known.date()),stocks={})
    dataset['nifty_daily']=data.chunk('daily',lambda:[c['previous_nifty']]);dataset['nifty_minute']=data.chunk('nifty',lambda:c['nifty'])
    for symbol in c['stocks']:
        dataset['stocks'][symbol]=dict(daily=data.chunk(symbol+'d',lambda symbol=symbol:[c['previous'][symbol]]),minute=data.chunk(symbol+'m',lambda symbol=symbol:c['stocks'][symbol]))
    store.put('stock_dataset','d',dataset);store.put('stock_universe','u',u)
    original=dict(engine='nifty50',target_pct=2.4,stop_loss_pct=.8,entry_trigger='stock_confirmation')
    store.put('stock_settings','nifty50',original)
    raw=dict(catalog_complete=True,contracts=contracts(),candles=[dict(security_id='900',**b.model_dump(mode='json')) for b in rows])
    with TestClient(app) as client:
        assert client.get('/api/stocks/state?engine=stock_options').status_code==401
        client.headers['X-Condor-Request']='1';client.post('/api/login',json={'password':(tmp_path/'admin-password.txt').read_text()})
        state=client.get('/api/stocks/state?engine=stock_options').json()
        assert state['settings']['target_pct']==2.4 and state['settings']['entry_trigger']=='stock_confirmation'
        assert state['settings']['nifty_cost_sl_points']==60
        response=client.post('/api/stocks/option-archives',json=dict(name='Verified fixture',text=json.dumps(raw)))
        assert response.status_code==200
        archive=response.json()['option_archive_id']
        response=client.post('/api/stocks/backtests',json=dict(dataset_id='d',settings=s.model_dump(mode='json'),option_expiry='2026-11-30',option_archive_id=archive))
        assert response.status_code==200;key=response.json()['id']
        for _ in range(100):
            job=store.get('job',key)
            if job['status']!='running':break
            time.sleep(.01)
        assert job['status']=='complete',job
        result=client.get('/api/stocks/backtests/'+job['result']['stock_backtest_id']).json()
        assert result['trades'][0]['instrument']=='OPTSTK'
        assert result['option_history']['source']=='verified_archive'
        exported=client.get('/api/stocks/backtests/'+job['result']['stock_backtest_id']+'/csv').text
        assert 'underlying_entry' in exported and 'OPTSTK' in exported
        assert store.get('stock_settings','nifty50')==original


def test_disabled_nifty_cost_sl_does_not_require_history_or_quotes():
    from app.stock_nifty_stop import reference,historical_trigger,live_reference,live_trigger
    s=stock_defaults('stock_options')
    assert s.nifty_cost_sl_points==60 and not s.nifty_cost_sl_enabled
    assert reference({},START,s) is None
    assert not historical_trigger({},START,25000,1,s)
    assert live_reference(None,None,s) is None
    assert not live_trigger(None,{'nifty_entry':25000},None,s)
    legacy=s.model_dump();legacy.pop('nifty_cost_sl_enabled')
    assert StockSettings.from_snapshot(legacy).nifty_cost_sl_enabled
    assert not StockSettings.from_snapshot(s.model_dump()).nifty_cost_sl_enabled


@pytest.mark.parametrize('engine',['nifty50','stock_options'])
def test_replay_disabled_nifty_trail_keeps_original_stop(engine):
    if engine=='stock_options':
        c,sel,a,known,bias,s,rows,u=option_fixture()
    else:
        c,sel,a,known,bias,s=replay_fixture(1)
    s.engine=engine;s.nifty_cost_sl_enabled=False;s.nifty_cost_sl_points=60
    s.cost_sl_enabled=False;s.max_holding_minutes=1
    c['nifty']=[]  # Disabled rule needs no Nifty position candles.
    trade=simulate_trade(c,sel,a,known,bias,s)
    assert not trade['cost_sl_active'] and trade['nifty_entry'] is None
    assert trade['reason']=='max_holding_time'
