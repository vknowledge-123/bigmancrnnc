from datetime import date, datetime, timedelta

import pytest

from app.backtest import run_backtest
from app.history import validate_dataset, parse_csv
from app.models import Bar, Dataset, OptionBar, Settings, BacktestRequest, IST, HistoryRequest
from app.strategy import bias_from, previous_candle, strikes, payoff_summary


def candle(stamp, price, close=None):
    close=price if close is None else close
    return Bar(timestamp=stamp,open=price,high=max(price,close)+1,low=min(price,close)-1,close=close)


@pytest.fixture
def tiny():
    day=date(2026,10,26); expiry=date(2026,10,29)
    settings=Settings(entry_time='09:25',exit_time='09:28',slippage_points=0,fee_per_order=0,turnover_cost_bps=0)
    daily=[candle(datetime(2026,10,23,tzinfo=IST),24900,25000)]
    spot=[]; options=[]
    legs=strikes(25000,'bullish',settings)
    for minute in range(4):
        stamp=datetime(2026,10,26,9,25,tzinfo=IST)+timedelta(minutes=minute)
        spot.append(candle(stamp,25000))
        for leg in legs:
            price=10 if leg['side']>0 else 30
            options.append(OptionBar(**candle(stamp,price).model_dump(),expiry=expiry,strike=leg['strike'],option_type=leg['option_type'],lot_size=50))
    dataset=Dataset(name='fixture',daily=daily,spot=spot,options=options)
    request=BacktestRequest(dataset_id='test',start_date=day,end_date=day,settings=settings)
    return dataset,request


def test_previous_session_friday_and_excludes_same_day(tiny):
    ds,req=tiny
    ds.daily.append(candle(datetime(2026,10,26,tzinfo=IST),25000,24000))
    assert bias_from(previous_candle(ds.daily,req.start_date))=='bullish'
    assert previous_candle(ds.daily,req.start_date).timestamp.date()==date(2026,10,23)


@pytest.mark.parametrize('bias,put,call',[('bullish',24850,25400),('bearish',24600,25150)])
def test_strikes(bias,put,call):
    legs=strikes(25000,bias,Settings())
    assert next(l['strike'] for l in legs if l['role']=='short_put')==put
    assert next(l['strike'] for l in legs if l['role']=='short_call')==call
    assert legs[0]['strike']==put-100 and legs[1]['strike']==call+100


def test_outward_rounding():
    legs=strikes(25024,'bullish',Settings())
    assert legs[2]['strike']==24850 and legs[3]['strike']==25450


def test_doji_skips(tiny):
    ds,req=tiny; ds.daily[0].close=ds.daily[0].open
    result=run_backtest(ds,req)
    assert result['metrics']['trades']==0
    assert result['days'][0]['status']=='skipped'


def test_flat_premiums_close_at_cutoff(tiny):
    ds,req=tiny; result=run_backtest(ds,req)
    row=result['days'][0]
    assert row['status']=='closed' and row['pnl']==0
    assert row['credit_cash']==2000 and row['expiry_max_loss']==3000
    assert row['reason']=='square_off' and row['exit_time'][11:16]=='09:28'


def test_intraday_marks_use_candle_completion_and_stop_at_exit(tiny):
    ds,req=tiny
    for b in ds.options:
        if b.strike in (24850,25400) and b.timestamp.minute==25:
            b.close=10; b.low=9
    result=run_backtest(ds,req)
    day=result['days'][0]; marks=day['intraday_curve']
    assert day['exit_time'][11:16]=='09:26'
    assert len(marks)==2  # First minute's close, then execution at next open.
    assert [p['kind'] for p in marks]==['minute_close','exit_open']
    assert marks[0]['bar_time'][11:16]=='09:25'
    assert all(p['time'][11:16]=='09:26' for p in marks)
    assert marks[-1]['pnl']==day['pnl']
    assert day['intraday_summary']['first_profit']==marks[0]
    assert day['intraday_summary']['profitable_observations']==1


def test_intraday_net_includes_both_sides_of_costs(tiny):
    ds,req=tiny
    req.settings.fee_per_order=20
    day=run_backtest(ds,req)['days'][0]
    assert all(p['fees']==160 and p['gross_pnl']==0 and p['pnl']==-160 for p in day['intraday_curve'])
    assert day['intraday_summary']['first_profit'] is None
    assert day['intraday_summary']['profitable_observations']==0
    assert day['intraday_summary']['best']['pnl']==-160


def test_incomplete_day_does_not_expose_partial_path_as_complete(tiny):
    ds,req=tiny
    ds.options=[b for b in ds.options if b.timestamp.minute!=27]
    result=run_backtest(ds,req)
    assert result['days'][0]['status']=='incomplete'
    assert 'intraday_curve' not in result['days'][0]
    assert result['equity_curve']==[]


def test_close_signal_executes_next_open_with_gap(tiny):
    ds,req=tiny
    for b in ds.options:
        if b.strike in (24850,25400):
            if b.timestamp.minute==25: b.close=10; b.low=9
            if b.timestamp.minute==26: b.open=20; b.low=19; b.high=31
    row=run_backtest(ds,req)['days'][0]
    assert row['reason']=='profit_target'
    assert row['exit_time'][11:16]=='09:26'
    assert row['pnl']==1000  # signal close suggested 2000, next open only fills 1000


def test_missing_fixed_strike_never_uses_new_atm(tiny):
    ds,req=tiny
    affected=next(b for b in ds.options if b.strike==24850 and b.timestamp.minute==26)
    affected.strike=24900
    result=run_backtest(ds,req)
    assert result['metrics']['incomplete']==1 and result['metrics']['net_pnl']==0
    assert result['days'][0]['pnl'] is None
    assert '24850PE' in result['days'][0]['reason']


class FixedHistoryBroker:
    def __init__(self,dataset):
        self.dataset=dataset
        self.calls=[]

    def resolve(self,legs,expiry):
        return [dict(**leg,expiry=str(expiry),security_id=str(i+1),lot_size=50) for i,leg in enumerate(legs)]

    def option_history(self,day,contract):
        self.calls.append(contract)
        return [Bar(**{k:v for k,v in b.model_dump().items() if k not in ('expiry','strike','option_type','lot_size')})
                for b in self.dataset.options if b.timestamp.date()==day
                and b.strike==contract['strike'] and b.option_type==contract['option_type']]


class DirectHistoryBroker(FixedHistoryBroker):
    def daily(self,*args): return self.dataset.daily
    def spot_history(self,*args): return self.dataset.spot
    def master(self): return [dict(expiry=str(self.dataset.options[0].expiry),lot_size=50)]


def fixed_request(req):
    from app.models import FixedHistoryRequest
    return FixedHistoryRequest(session_date=req.start_date,expiry_date='2026-10-29',
        historical_lot_size=50,settings=req.settings)


def test_direct_history_selects_four_contracts_and_never_calls_rolling(tiny):
    from app.history import download_fixed_history
    ds,req=tiny;broker=DirectHistoryBroker(ds)
    result=download_fixed_history(broker,fixed_request(req))
    assert result.source=='dhan_fixed'
    assert len(broker.calls)==4
    assert {b.strike for b in result.options}=={24750,24850,25400,25500}
    assert result.metadata['selection_time'][11:16]=='09:25'
    assert result.metadata['selection_spot']==25000
    assert run_backtest(result,req)['metrics']['trades']==1


def test_direct_history_keeps_missing_minutes_incomplete(tiny):
    from app.history import download_fixed_history
    ds,req=tiny
    ds.options=[b for b in ds.options if not (b.strike==24850 and b.timestamp.minute==26)]
    result=download_fixed_history(DirectHistoryBroker(ds),fixed_request(req))
    assert run_backtest(result,req)['metrics']['incomplete']==1


def test_direct_history_rejects_lot_mismatch_before_fetching_options(tiny):
    from app.history import download_fixed_history
    ds,req=tiny;broker=DirectHistoryBroker(ds)
    request=fixed_request(req).model_copy(update={'historical_lot_size':65})
    with pytest.raises(ValueError,match='units per lot disagree'):
        download_fixed_history(broker,request)
    assert broker.calls==[]


def test_direct_history_api_exposes_expiries_and_saves_replay(tiny,tmp_path):
    from app.main import create_app
    from fastapi.testclient import TestClient
    ds,req=tiny;broker=DirectHistoryBroker(ds)
    app=create_app(tmp_path,start_worker=False,broker_factory=lambda *a:broker)
    app.state.store.credentials({'client_id':'123','access_token':'test-private'})
    with TestClient(app) as c:
        c.headers['X-Condor-Request']='1'
        c.post('/api/login',json={'password':(tmp_path/'admin-password.txt').read_text()}).raise_for_status()
        assert c.get('/health').json()['history_workflow']==2
        assert c.get('/api/state').json()['history_workflow']==2
        assert c.get('/api/data/available-expiries').json()==[{'expiry':'2026-10-29','lot_sizes':[50]}]
        response=c.post('/api/data/dhan-fixed',json=fixed_request(req).model_dump(mode='json'))
        assert response.status_code==200
        key=response.json()['id'];app.state.jobs.active[key][1].join(timeout=10)
        job=app.state.store.get('job',key)
        assert job['status']=='complete' and job['result']['metrics']['trades']==1
        saved=app.state.store.get('dataset',job['result']['dataset_id'])
        assert saved['source']=='dhan_fixed' and len(saved['options'])==16


def completion_request(req):
    from app.models import CompleteHistoryRequest
    return CompleteHistoryRequest(**req.model_dump(),historical_lot_size=50)


def test_complete_fixed_contracts_corrects_units_without_mutating_original(tiny):
    from app.history import complete_contract_history
    ds,req=tiny
    broken=ds.model_copy(deep=True)
    broken.source='dhan_rolling'
    broken.options=[b.model_copy(update={'lot_size':1}) for b in broken.options if b.strike!=25500]
    before=broken.model_dump()
    broker=FixedHistoryBroker(ds)
    repaired=complete_contract_history(broker,broken,completion_request(req))
    assert len(broker.calls)==4
    assert broken.model_dump()==before
    assert {b.lot_size for b in repaired.options}=={50}
    assert repaired.metadata['previous_units_per_lot']==[1]
    result=run_backtest(repaired,req)
    assert result['metrics']['trades']==1 and result['metrics']['incomplete']==0
    assert result['days'][0]['quantity']==50


def test_fixed_download_does_not_fill_missing_minutes_from_rolling(tiny):
    from app.history import complete_contract_history
    ds,req=tiny
    ds.source='dhan_rolling'
    sparse=ds.model_copy(deep=True)
    sparse.options=[b for b in sparse.options if not (b.strike==24850 and b.timestamp.minute==26)]
    repaired=complete_contract_history(FixedHistoryBroker(sparse),ds,completion_request(req))
    result=run_backtest(repaired,req)
    assert result['metrics']['incomplete']==1
    assert result['days'][0]['data_issue']['strike']==24850


def test_fixed_download_unresolved_contract_has_actionable_error(tiny):
    from app.history import complete_contract_history
    from app.dhan import BrokerError
    ds,req=tiny; ds.source='dhan_rolling'
    class Unavailable(FixedHistoryBroker):
        def resolve(self,*args): raise BrokerError('Contract unavailable')
    with pytest.raises(BrokerError,match='expired contracts'):
        complete_contract_history(Unavailable(ds),ds,completion_request(req))


def test_fixed_download_rejects_wrong_units_before_download(tiny):
    from app.history import complete_contract_history
    ds,req=tiny; ds.source='dhan_rolling'
    broker=FixedHistoryBroker(ds)
    request=completion_request(req).model_copy(update={'historical_lot_size':65})
    with pytest.raises(ValueError,match='units per lot disagree'):
        complete_contract_history(broker,ds,request)
    assert broker.calls==[]


def test_fixed_download_cancelled_before_download(tiny):
    from app.history import complete_contract_history
    ds,req=tiny; ds.source='dhan_rolling'
    broker=FixedHistoryBroker(ds)
    with pytest.raises(ValueError,match='cancelled'):
        complete_contract_history(broker,ds,completion_request(req),cancelled=lambda:True)
    assert broker.calls==[]


def test_number_of_lots_cannot_be_used_as_historical_units(tiny):
    from app.models import CompleteHistoryRequest
    ds,req=tiny
    for b in ds.options: b.lot_size=1
    result=run_backtest(ds,req)
    assert result['metrics']['trades']==0 and result['metrics']['incomplete']==1
    assert 'units per lot' in result['days'][0]['reason']
    with pytest.raises(ValueError):
        CompleteHistoryRequest(**req.model_dump(),historical_lot_size=1)
    with pytest.raises(ValueError):
        HistoryRequest(session_date='2026-10-26',expiry_date='2026-10-29',historical_lot_size=1,mapping_confirmed=True)


def test_completion_endpoint_saves_new_dataset_and_result(tiny,tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    ds,req=tiny; ds.source='dhan_rolling'
    broker=FixedHistoryBroker(ds)
    app=create_app(tmp_path,start_worker=False,broker_factory=lambda *a:broker)
    store=app.state.store
    store.put('dataset','test',ds.model_dump(mode='json'))
    store.credentials({'client_id':'123','access_token':'test-private'})
    with TestClient(app) as c:
        c.headers['X-Condor-Request']='1'
        assert c.post('/api/login',json={'password':(tmp_path/'admin-password.txt').read_text()}).status_code==200
        response=c.post('/api/data/complete-contracts',json=completion_request(req).model_dump(mode='json'))
        assert response.status_code==200
        key=response.json()['id']
        app.state.jobs.active[key][1].join(timeout=10)
        job=store.get('job',key)
        assert job['status']=='complete'
        assert job['result']['dataset_id']!='test'
        assert store.get('dataset','test')==ds.model_dump(mode='json')
        result=c.get('/api/backtests/'+job['result']['backtest_id']).json()
        assert result['metrics']['trades']==1
        assert result['dataset_id']==job['result']['dataset_id']


def test_auto_history_repairs_gap_and_keeps_original(tiny):
    from app.backtest_history import run_with_history
    ds,req=tiny; ds.source='dhan_rolling'
    broken=ds.model_copy(deep=True)
    broken.options=[b for b in broken.options if not (b.strike==24850 and b.timestamp.minute==26)]
    broker=FixedHistoryBroker(ds)
    result,repaired=run_with_history(broken,req,lambda:broker)
    assert result['metrics']['trades']==1 and result['metrics']['incomplete']==0
    assert result['history_completion'][0]['status']=='complete'
    assert repaired is not broken and len(broken.options)==15
    assert len(broker.calls)==4
    assert repaired.metadata['confirmed_units_per_lot']==50


@pytest.mark.parametrize('source,missing',[('csv',True),('dhan_rolling',False)])
def test_auto_history_does_not_connect_for_csv_or_complete_data(tiny,source,missing):
    from app.backtest_history import run_with_history
    ds,req=tiny; ds.source=source
    if missing: ds.options.pop()
    def unavailable(): raise AssertionError('Unexpected broker connection')
    result,repaired=run_with_history(ds,req,unavailable)
    assert repaired is ds


def test_auto_history_unavailable_preserves_incomplete_result(tiny):
    from app.backtest_history import run_with_history
    from app.dhan import BrokerError
    ds,req=tiny; ds.source='dhan_rolling'; ds.options.pop()
    def unavailable(): raise BrokerError('Contract unavailable')
    result,repaired=run_with_history(ds,req,unavailable)
    assert repaired is ds and result['metrics']['incomplete']==1
    assert result['history_completion'][0]['message']=='Contract unavailable'
    assert result['days'][0]['pnl'] is None


def test_auto_history_never_guesses_lot_size(tiny):
    from app.backtest_history import run_with_history
    ds,req=tiny; ds.source='dhan_rolling'
    for b in ds.options: b.lot_size=1
    ds.options=[b for b in ds.options if b.strike!=25500]
    def unavailable(): raise AssertionError('Must confirm units before connecting')
    result,repaired=run_with_history(ds,req,unavailable)
    assert result['metrics']['incomplete']==1
    assert 'units per lot' in result['history_completion'][0]['message']


def test_auto_history_still_missing_does_not_invent_prices(tiny):
    from app.backtest_history import run_with_history
    ds,req=tiny; ds.source='dhan_rolling'
    ds.options=[b for b in ds.options if not (b.strike==24850 and b.timestamp.minute==26)]
    result,repaired=run_with_history(ds,req,lambda:FixedHistoryBroker(ds))
    assert result['metrics']['incomplete']==1
    assert result['history_completion'][0]['status']=='still_incomplete'
    assert result['equity_curve']==[]


def test_normal_backtest_endpoint_auto_completes_history(tiny,tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    ds,req=tiny; ds.source='dhan_rolling'
    broker=FixedHistoryBroker(ds)
    broken=ds.model_copy(deep=True)
    broken.options=[b for b in broken.options if not (b.strike==24850 and b.timestamp.minute==26)]
    app=create_app(tmp_path,start_worker=False,broker_factory=lambda *a:broker)
    store=app.state.store
    store.put('dataset','test',broken.model_dump(mode='json'))
    store.credentials({'client_id':'123','access_token':'test-private'})
    with TestClient(app) as c:
        c.headers['X-Condor-Request']='1'
        c.post('/api/login',json={'password':(tmp_path/'admin-password.txt').read_text()}).raise_for_status()
        response=c.post('/api/backtests',json=req.model_dump(mode='json'))
        assert response.status_code==200
        key=response.json()['id'];app.state.jobs.active[key][1].join(timeout=10)
        job=store.get('job',key)
        assert job['status']=='complete' and job['result']['metrics']['incomplete']==0
        assert job['result']['dataset_id']!='test'
        assert store.get('dataset','test')==broken.model_dump(mode='json')


def test_costs_include_both_sides_all_legs(tiny):
    ds,req=tiny
    req.settings=Settings(**{**req.settings.model_dump(),'fee_per_order':20})
    row=run_backtest(ds,req)['days'][0]
    assert row['fees']==160 and row['pnl']==-160


def test_future_bias_not_used(tiny):
    ds,req=tiny
    original=run_backtest(ds,req)
    ds.daily.append(candle(datetime(2026,10,27,tzinfo=IST),25000,20000))
    assert run_backtest(ds,req)==original


def test_duplicates_rejected(tiny):
    ds,_=tiny; ds.options.append(ds.options[0])
    with pytest.raises(ValueError,match='Duplicate'): validate_dataset(ds)


def test_csv_requires_timezone():
    with pytest.raises(ValueError,match='Row 2'):
        parse_csv('kind,timestamp,open,high,low,close\ndaily,2026-10-23,10,12,9,11','invalid')


def test_history_requires_expiry_mapping():
    with pytest.raises(ValueError,match='Confirm'):
        HistoryRequest(session_date='2026-10-26',expiry_date='2026-10-29',historical_lot_size=50)


@pytest.mark.parametrize('values',[{'near_distance':151},{'exit_time':'09:20'},{'lots':0},{'slippage_points':float('nan')},{'far_distance':100}])
def test_settings_validation(values):
    with pytest.raises(ValueError): Settings(**values)
