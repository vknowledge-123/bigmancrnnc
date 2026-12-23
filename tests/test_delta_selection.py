from datetime import date, datetime, timedelta
import math

import pytest

from app.models import Bar, OptionBar, Dataset, Settings, BacktestRequest, FixedHistoryRequest, IST
from app.delta_selection import bs_price_delta, estimate_delta, choose_delta_legs, historical_delta_legs, live_delta_legs, DeltaSelectionError
from app.backtest import run_backtest
from app.history import download_fixed_history


def test_black_scholes_known_value():
    price,delta=bs_price_delta(100,100,1,.2,.05,0,'CE')
    assert price==pytest.approx(10.45058357)
    assert delta==pytest.approx(.63683065)
    put,pdelta=bs_price_delta(100,100,1,.2,.05,0,'PE')
    assert price-put==pytest.approx(100-100*math.exp(-.05))
    assert delta-pdelta==pytest.approx(1)


@pytest.fixture
def sample():
    entry=datetime(2026,10,26,9,25,tzinfo=IST); expiry=date(2026,10,29)
    settings=Settings(selection_mode='delta',exit_time='09:28',slippage_points=0,fee_per_order=0,turnover_cost_bps=0)
    spot=[];options=[]
    for minute in range(-1,4):
        stamp=entry+timedelta(minutes=minute)
        spot.append(Bar(timestamp=stamp,open=25000,close=25000,high=25001,low=24999))
        for strike in range(24000,26001,50):
            for kind in ('CE','PE'):
                years=(datetime.combine(expiry,datetime.min.time().replace(hour=15,minute=30),IST)-entry).total_seconds()/(365*86400)
                premium=bs_price_delta(25000,strike,years,.15,.06,0,kind)[0]
                premium=max(.01,premium)
                options.append(OptionBar(timestamp=stamp,expiry=expiry,strike=strike,option_type=kind,
                    lot_size=65,open=premium,high=premium+.01,low=max(.001,premium-.01),close=premium,volume=100))
    daily=[Bar(timestamp=entry.replace(day=23,hour=0,minute=0),open=24900,close=25000,high=25001,low=24899)]
    ds=Dataset(name='Delta fixture',daily=daily,spot=spot,options=options)
    return ds,BacktestRequest(dataset_id='fixture',start_date=entry.date(),end_date=entry.date(),settings=settings),entry,expiry


def test_implied_vol_recovers_input_and_signed_delta(sample):
    ds,req,entry,expiry=sample
    for kind in ('CE','PE'):
        b=next(b for b in ds.options if b.strike==25000 and b.option_type==kind)
        delta,iv=estimate_delta(25000,25000,b.close,expiry,entry,kind,req.settings)
        assert iv==pytest.approx(.15,abs=1e-8)
        assert (-1<delta<0) if kind=='PE' else (0<delta<1)
    with pytest.raises(ValueError):estimate_delta(25000,25000,30000,expiry,entry,'CE',req.settings)


@pytest.mark.parametrize('bias',['bullish','bearish'])
def test_delta_targets_reverse_with_bias_and_keep_hedges(sample,bias):
    ds,req,entry,expiry=sample
    legs,audit=historical_delta_legs(ds,entry,expiry,bias,req.settings)
    assert legs[0]['strike']==legs[2]['strike']-100
    assert legs[1]['strike']==legs[3]['strike']+100
    assert legs[2]['strike']<25000<legs[3]['strike']
    for leg in legs[2:]:
        assert abs(abs(leg['selected_delta'])-audit['targets'][leg['option_type']])<=.05
    assert audit['targets']['PE']==(.3 if bias=='bullish' else .15)


def test_delta_selection_does_not_use_entry_or_future_prices(sample):
    ds,req,entry,expiry=sample
    before=historical_delta_legs(ds,entry,expiry,'bullish',req.settings)
    for b in ds.options:
        if b.timestamp>=entry:b.open=b.close=b.high=b.low=500
    for b in ds.spot:
        if b.timestamp>=entry:b.open=b.close=b.high=b.low=30000
    assert historical_delta_legs(ds,entry,expiry,'bullish',req.settings)==before
    assert before[1]['candle_start'][11:16]=='09:24'


def test_delta_missing_previous_minute_is_explicit(sample):
    ds,req,entry,expiry=sample
    ds.options=[b for b in ds.options if b.timestamp>=entry]
    result=run_backtest(ds,req)
    assert result['metrics']['incomplete']==1
    assert result['days'][0]['selection_issue'] is True
    assert result['equity_curve']==[]


def test_wrong_sign_and_outside_tolerance_are_rejected():
    s=Settings(selection_mode='delta')
    with pytest.raises(DeltaSelectionError):
        choose_delta_legs(25000,'bullish',s,[dict(strike=24900,option_type='PE',delta=.3)],set())
    with pytest.raises(DeltaSelectionError,match='within delta target'):
        choose_delta_legs(25000,'bullish',s,[dict(strike=24900,option_type='PE',delta=-.49)],set())


class DeltaBroker:
    def __init__(self,ds,entry,expiry):
        self.ds=ds;self.entry=entry;self.expiry=expiry;self.calls=[]
        keys=sorted({(b.strike,b.option_type) for b in ds.options})
        self.rows=[dict(strike=k,option_type=t,expiry=str(expiry),security_id=str(i),lot_size=65,tick_size=.05)
                   for i,(k,t) in enumerate(keys)]
    def daily(self,*args):return self.ds.daily
    def spot_history(self,*args):return self.ds.spot
    def master(self):return self.rows
    def resolve(self,legs,expiry):
        return [{**l,**next(r for r in self.rows if r['strike']==l['strike'] and r['option_type']==l['option_type'])} for l in legs]
    def option_history(self,day,contract):
        self.calls.append(contract)
        return [Bar(**{k:v for k,v in b.model_dump().items() if k not in ('expiry','strike','option_type','lot_size')})
                for b in self.ds.options if b.strike==contract['strike'] and b.option_type==contract['option_type']]
    def chain(self,expiry):
        oc={}
        for r in self.rows:
            b=next(b for b in self.ds.options if b.strike==r['strike'] and b.option_type==r['option_type'])
            delta,_=estimate_delta(25000,b.strike,b.close,self.expiry,self.entry,b.option_type,Settings())
            oc.setdefault(str(b.strike),{})[b.option_type.lower()]={'security_id':r['security_id'],'greeks':{'delta':delta}}
        return dict(last_price=25000,oc=oc)


def test_direct_delta_download_reproduces_selection_and_preserves_mode(sample):
    ds,req,entry,expiry=sample;broker=DeltaBroker(ds,entry,expiry)
    request=FixedHistoryRequest(session_date=entry.date(),expiry_date=expiry,historical_lot_size=65,settings=req.settings)
    downloaded=download_fixed_history(broker,request)
    assert downloaded.metadata['selection_mode']=='delta'
    result=run_backtest(downloaded,req)
    assert result['metrics']['trades']==1
    assert result['days'][0]['selection']['method']=='estimated_black_scholes'
    assert result['days'][0]['selected_legs']==historical_delta_legs(ds,entry,expiry,'bullish',req.settings)[0]


def test_auto_download_expands_point_dataset_for_delta_backtest(sample):
    from app.backtest_history import run_with_history
    ds,req,entry,expiry=sample;broker=DeltaBroker(ds,entry,expiry)
    narrow=ds.model_copy(deep=True);narrow.source='dhan_fixed'
    narrow.options=[b for b in narrow.options if b.strike in (24750,24850,25400,25500)]
    result,repaired=run_with_history(narrow,req,lambda:broker)
    assert result['metrics']['trades']==1
    assert result['history_completion'][0]['status']=='complete'
    assert repaired is not narrow
    assert repaired.metadata['delta_sessions'][str(entry.date())]==1500


def test_live_uses_broker_greeks_and_matches_security_ids(sample):
    ds,req,entry,expiry=sample;broker=DeltaBroker(ds,entry,expiry)
    legs,audit=live_delta_legs(broker,expiry,'bullish',req.settings)
    assert audit['method']=='dhan_live_chain'
    assert len(legs)==4 and all('security_id' in l for l in legs)
    resolve=broker.resolve
    broker.resolve=lambda *a:[{**l,'security_id':'WRONG'} for l in resolve(*a)]
    with pytest.raises(DeltaSelectionError,match='IDs disagree'):live_delta_legs(broker,expiry,'bullish',req.settings)


def test_settings_validate_delta_ranges():
    with pytest.raises(ValueError):Settings(near_delta=.1,far_delta=.3)
    with pytest.raises(ValueError):Settings(selection_mode='delta',entry_time='09:15')


@pytest.mark.parametrize('bias,kind',[('bullish','PE'),('bearish','CE')])
def test_directional_delta_requires_only_bias_side(sample,bias,kind):
    ds,req,entry,expiry=sample;req.settings.strategy='credit_spread'
    ds.options=[b for b in ds.options if b.option_type==kind]
    if bias=='bearish':ds.daily[0].close=24899
    selected,audit=historical_delta_legs(ds,entry,expiry,bias,req.settings)
    assert len(selected)==2
    assert audit['targets']=={kind:.3}
    assert abs(abs(selected[1]['selected_delta'])-.3)<=req.settings.delta_tolerance
    result=run_backtest(ds,req)
    assert result['metrics']['trades']==1 and len(result['days'][0]['legs'])==2


def test_all_point_selected_legs_receive_estimated_greeks(sample):
    ds,req,entry,expiry=sample
    req.settings.selection_mode='points'
    result=run_backtest(ds,req)
    day=result['days'][0]
    assert day['status']=='closed' and len(day['legs'])==4
    for leg in day['legs']:
        assert leg['entry_delta'] is not None
        assert leg['entry_iv_pct']==pytest.approx(15)
        assert 'selected_delta' not in leg  # Annotation must not claim delta selected these strikes.
        assert (-1<leg['entry_delta']<0) if leg['option_type']=='PE' else (0<leg['entry_delta']<1)


def test_missing_greek_inputs_do_not_change_trade_or_invent_delta(sample):
    from copy import deepcopy
    from app.delta_selection import add_entry_greeks
    ds,req,entry,expiry=sample;req.settings.selection_mode='points'
    result=run_backtest(ds,req);before=deepcopy(result)
    ds.options=[b for b in ds.options if b.timestamp>=entry]
    add_entry_greeks(ds,result)
    assert result['metrics']==before['metrics'] and result['equity_curve']==before['equity_curve']
    assert result['days'][0]['pnl']==before['days'][0]['pnl']
    assert all(l['entry_delta'] is None and 'missing' in l['entry_greeks_issue'] for l in result['days'][0]['legs'])


def test_saved_point_result_api_adds_greeks_without_rewriting_original(sample,tmp_path):
    from app.main import create_app
    from fastapi.testclient import TestClient
    ds,req,entry,expiry=sample;req.settings.selection_mode='points'
    old=run_backtest(ds,req);old['dataset_id']='fixture'
    for d in old['days']:
        d.pop('entry_greeks',None)
        for l in d.get('legs',[]):
            l.pop('entry_delta',None);l.pop('entry_iv_pct',None)
    app=create_app(tmp_path,start_worker=False)
    app.state.store.put('dataset','fixture',ds.model_dump(mode='json'))
    app.state.store.put('backtest','old',old)
    with TestClient(app) as c:
        c.headers['X-Condor-Request']='1'
        c.post('/api/login',json={'password':(tmp_path/'admin-password.txt').read_text()}).raise_for_status()
        enriched=c.get('/api/backtests/old').json()
        assert all(l['entry_delta'] is not None for l in enriched['days'][0]['legs'])
        assert enriched['metrics']==old['metrics']
        assert app.state.store.get('backtest','old')==old
