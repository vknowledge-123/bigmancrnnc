from copy import deepcopy
from datetime import timedelta
import time
import pytest
from pydantic import ValidationError
from fastapi.testclient import TestClient
from app.models import Bar
from app.stock_models import StockBacktestRequest,HistoricalStockOptionUnits
from app.stock_option_rolling import RollingStockOptionHistory,parse_series
from app.stock_data import StockData
from app.stock_backtest import simulate_trade
from app.store import Store
from test_stock_options import option_fixture


class RollingBroker:
    def __init__(self,known):self.known=known;self.calls=[];self.jump=4;self.missing=False;self.conflict=False
    def call(self,method,path,p,group):
        assert method=='POST' and path=='/charts/rollingoption' and group=='history'
        self.calls.append(p);offset=0 if p['strike']=='ATM' else int(p['strike'][3:])
        strikes=[100+offset*4,100+(offset+1)*4,100+(offset+self.jump)*4]
        stamps=[self.known+timedelta(minutes=i) for i in [-1,0,1]]
        values=dict(timestamp=[b.timestamp() for b in stamps],strike=strikes,
            open=[5,6,7],high=[5,6,7],low=[5,6,7],close=[5,6,7],volume=[10]*3)
        if self.missing and offset==-1:
            for k in values:values[k]=values[k][:1]+values[k][2:]
        if self.conflict and offset==-2:
            values['strike'][0]=100;values['open'][0]=values['high'][0]=values['low'][0]=values['close'][0]=9
        return {'data':{'ce' if p['drvOptionType']=='CALL' else 'pe':values}}


def setup(tmp_path,bear=False):
    c,sel,a,known,bias,s,rows,u=option_fixture(bear)
    broker=RollingBroker(known);data=StockData(Store(tmp_path))
    units=[HistoricalStockOptionUnits(symbol=sel['symbol'],lot_size=10,tick_size=.05)]
    provider=RollingStockOptionHistory(data,broker,known.date()+timedelta(days=4),1,units)
    return provider,broker,(c,sel,a,known,bias,s)


@pytest.mark.parametrize('bear',[False,True])
def test_strike_freezes_from_preentry_and_survives_atm_move(tmp_path,bear):
    provider,b,args=setup(tmp_path,bear);c,sel,a,known,bias,s=args
    contract,rows=provider(sel,102,known,bias)
    assert contract['strike']==100 and contract['option_type']==('PE' if bear else 'CE')
    assert contract['selection_reference_time']==(known-timedelta(minutes=1)).isoformat()
    assert [r.open for r in rows]==[5,6]  # Next minute ATM+4 has lost strike 100.
    assert contract['security_id'].startswith('rolling:') and len(b.calls)==7
    assert all(p['instrument']=='OPTSTK' and p['securityId']==sel['security_id'] and p['expiryFlag']=='MONTH' for p in b.calls)
    assert b.calls[0]['toDate']==str(known.date()+timedelta(days=1))
    other=RollingStockOptionHistory(provider.data,b,provider.expiry,1,list(provider.units.values()))
    assert other(sel,102,known,bias)==(contract,rows) and len(b.calls)==7
    # No substitution for the missing fixed strike even when other ATM data exists.
    c['option_provider']=provider;s.max_holding_minutes=1
    with pytest.raises(ValueError,match='Missing fixed stock-option'):simulate_trade(*args)


def test_premium_exit_when_same_strike_remains_covered(tmp_path):
    provider,b,args=setup(tmp_path);b.jump=2
    c,sel,a,known,bias,s=args;c['option_provider']=provider;s.max_holding_minutes=1
    trade=simulate_trade(*args)
    assert trade['strike']==100 and trade['entry']==6 and trade['exit']==7
    assert trade['reason']=='max_holding_time' and trade['quantity']==10


def test_future_atm_does_not_change_selection(tmp_path):
    p,b,args=setup(tmp_path/'a');_,sel,_,known,bias,_=args
    before=p(sel,102,known,bias)[0]
    q,other,_=setup(tmp_path/'b');other.jump=20
    assert q(sel,102,known,bias)[0]==before


def test_conflicting_series_and_missing_units_fail(tmp_path):
    p,b,args=setup(tmp_path);_,sel,_,known,bias,_=args;b.conflict=True
    with pytest.raises(ValueError,match='disagree'):p(sel,102,known,bias)
    p.units={}
    with pytest.raises(ValueError,match='historical lot/tick'):p(sel,102,known,bias)


def test_parser_rejects_bad_arrays_and_duplicate_minutes(tmp_path):
    p,b,args=setup(tmp_path);known=args[3]
    payload=dict(strike='ATM',drvOptionType='CALL')
    raw=b.call('POST','/charts/rollingoption',payload,'history')
    wrong=deepcopy(raw);wrong['data']['ce']['strike'].pop()
    with pytest.raises(ValueError,match='arrays'):parse_series(wrong,'CE',known.date())
    wrong=deepcopy(raw);wrong['data']['ce']['timestamp'][1]=wrong['data']['ce']['timestamp'][0]
    with pytest.raises(ValueError,match='Duplicate'):parse_series(wrong,'CE',known.date())
    wrong=deepcopy(raw);wrong['data']['ce']['strike'][0]=float('nan')
    with pytest.raises(ValueError,match='Non-finite'):parse_series(wrong,'CE',known.date())
    for k in ['open','high','low','close']:raw['data']['ce'][k][0]=0
    assert len(parse_series(raw,'CE',known.date()))==2


def test_cancel_and_missing_preentry_are_not_cached_as_selection(tmp_path):
    p,b,args=setup(tmp_path);_,sel,_,known,bias,_=args
    p.cancel=lambda:True
    with pytest.raises(ValueError,match='cancelled'):p(sel,102,known,bias)
    assert not b.calls
    p.cancel=lambda:False
    with pytest.raises(ValueError,match='pre-entry'):p(sel,102,known-timedelta(minutes=5),bias)


def test_request_requires_metadata_and_rejects_conflicting_sources():
    *_,s,rows,u=option_fixture()
    raw=dict(dataset_id='d',settings=s,option_history_source='rolling',option_metadata_source='manual',option_expiry='2026-11-30',
        option_historical_units=[dict(symbol='INFY',lot_size=10,tick_size=.05)],option_rolling_confirmed=True)
    assert StockBacktestRequest(**raw).option_expiry_code==1
    for change in [dict(option_rolling_confirmed=False),dict(option_historical_units=[]),dict(option_expiry_code=0),
        dict(option_archive_id='archive'),dict(option_expiry='2099-01-01'),dict(option_historical_units=raw['option_historical_units']*2)]:
        with pytest.raises(ValidationError):StockBacktestRequest(**dict(raw,**change))


@pytest.mark.parametrize('metadata_mode',['manual','automatic'])
def test_rolling_api_result_has_source_mapping_and_csv(tmp_path,monkeypatch,metadata_mode):
    from app.main import create_app
    from app.stock_broker import StockBroker
    c,sel,a,known,bias,s,rows,u=option_fixture();s.max_holding_minutes=1
    fake=RollingBroker(known);fake.jump=2
    monkeypatch.setattr(StockBroker,'call',lambda self,*args:fake.call(*args))
    app=create_app(tmp_path,start_worker=False);store=app.state.store;data=app.state.stock_data
    store.credentials(dict(client_id='fake',access_token='fake'))
    dataset=dict(name='Rolling fixture',engine='nifty50',universe=u,universe_id='u',issues=[],status='complete',start=str(known.date()),end=str(known.date()),stocks={})
    dataset['nifty_daily']=data.chunk('daily',lambda:[c['previous_nifty']]);dataset['nifty_minute']=data.chunk('nifty',lambda:c['nifty'])
    for symbol in c['stocks']:
        dataset['stocks'][symbol]=dict(daily=data.chunk(symbol+'d',lambda symbol=symbol:[c['previous'][symbol]]),minute=data.chunk(symbol+'m',lambda symbol=symbol:c['stocks'][symbol]))
    store.put('stock_dataset','d',dataset)
    if metadata_mode=='automatic':
        from app.historical_stock_contracts import HistoricalStockContractMaster
        from test_historical_stock_contracts import content
        monkeypatch.setattr(HistoricalStockContractMaster,'fetch',lambda self,day:(content(known.date()),'https://nsearchives.nseindia.com/dated-fixture',(known-timedelta(days=1)).isoformat()))
    with TestClient(app) as client:
        client.headers['X-Condor-Request']='1';client.post('/api/login',json={'password':(tmp_path/'admin-password.txt').read_text()})
        payload=dict(dataset_id='d',settings=s.model_dump(mode='json'),option_expiry='2026-11-30',option_history_source='rolling',option_metadata_source='manual',option_rolling_confirmed=True,
            option_historical_units=[dict(symbol='INFY',lot_size=10,tick_size=.05)])
        bad=client.post('/api/stocks/backtests',json=dict(payload,option_expiry='2026-10-01'))
        assert bad.status_code==400
        if metadata_mode=='automatic':
            payload.update(option_metadata_source='automatic',option_expiry=None,option_historical_units=[],option_rolling_confirmed=False)
        response=client.post('/api/stocks/backtests',json=payload);assert response.status_code==200,response.text
        for _ in range(100):
            job=store.get('job',response.json()['id'])
            if job['status']!='running':break
            time.sleep(.01)
        assert job['status']=='complete',job
        key=job['result']['stock_backtest_id'];result=client.get('/api/stocks/backtests/'+key).json()
        assert result['option_history']['source']=='dhan_expired_rolling'
        assert result['trades'][0]['strike']==100 and result['metrics']['incomplete']==0
        assert ('USER_VERIFIED' if metadata_mode=='manual' else 'NSE_SESSION_CONTRACT_MASTER') in client.get('/api/stocks/backtests/'+key+'/csv').text
        if metadata_mode=='automatic':
            assert result['option_history']['catalogs'][0]['contracts']>0
            assert result['trades'][0]['expiry']==str(known.date())
            assert not result['option_history']['historical_units']
