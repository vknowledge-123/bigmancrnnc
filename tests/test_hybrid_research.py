from datetime import date,datetime,time,timedelta
from copy import deepcopy
import pytest
from app.models import Dataset,Bar,OptionBar,Settings,IST,StartRequest
from app.hybrid_models import HybridRequest,PairHistoryRequest,ExpiryPair
from app.hybrid_research import merge_history,expiry_pair,select_legs,signal,replay,study,stress_risk,SkipEntry
from app.delta_selection import bs_price_delta
from test_api_dhan import client


@pytest.fixture(scope='module')
def history():
    spot=[];options=[];daily=[]
    for day in (date(2026,11,19)+timedelta(days=i) for i in range(8)):
        daily.append(Bar(timestamp=datetime.combine(day,time(),IST),open=24980,high=25100,low=24900,close=25000))
    for day in (date(2026,11,23)+timedelta(days=i) for i in range(4)):
        start=datetime.combine(day,time(9,15),IST)
        for minute in range(66):
            at=start+timedelta(minutes=minute)
            spot.append(Bar(timestamp=at,open=25000,high=25005,low=24995,close=25000))
            for expiry in (date(2026,12,1),date(2026,12,8)):
                years=(datetime.combine(expiry,time(15,30),IST)-(at+timedelta(minutes=1))).total_seconds()/(365*86400)
                for strike in range(24000,26001,50):
                    for kind in ('CE','PE'):
                        price=max(.01,bs_price_delta(25000,strike,years,.15,.06,0,kind)[0])
                        options.append(OptionBar(timestamp=at,expiry=expiry,strike=strike,option_type=kind,lot_size=65,
                            open=price,high=price,low=price,close=price))
    return Dataset(name='Synthetic test fixture',spot=spot,options=options,daily=daily)


def request(mode='directional'):
    return HybridRequest(dataset_ids=['test'],start_date='2026-11-23',training_end='2026-11-25',end_date='2026-11-26',mode=mode,risk_budget=50000,
        settings=Settings(strategy='credit_spread',selection_mode='delta',exit_time='10:20',slippage_points=0,fee_per_order=0,turnover_cost_bps=0))


def entry():return datetime(2026,11,23,10,15,tzinfo=IST)


@pytest.mark.parametrize('bias,t',[('bullish','CE'),('bearish','PE')])
def test_diagonal_geometry_and_per_leg_expiry(history,bias,t):
    req=request();near,far,_=expiry_pair(history,entry().date(),req)
    legs,audit=select_legs(history,entry(),bias,near,far,'diagonal',req)
    long,short=legs
    assert long['expiry']==str(far) and short['expiry']==str(near)
    assert long['option_type']==short['option_type']==t
    assert (long['strike']<short['strike']) if bias=='bullish' else (long['strike']>short['strike'])
    assert abs(abs(long['entry_delta'])-.6)<=req.delta_tolerance
    assert abs(abs(short['entry_delta'])-.3)<=req.delta_tolerance
    assert audit['candle_start'][11:16]=='10:14'


def test_double_calendar_keeps_same_strikes_different_expiries(history):
    req=request('range');near,far,_=expiry_pair(history,entry().date(),req)
    legs,_=select_legs(history,entry(),'neutral',near,far,'double_calendar',req)
    assert len(legs)==4
    for t in ('CE','PE'):
        pair=[l for l in legs if l['option_type']==t]
        assert pair[0]['strike']==pair[1]['strike']
        assert pair[0]['expiry']!=pair[1]['expiry'] and pair[0]['reference_price']!=pair[1]['reference_price']


def test_no_future_prices_change_selection_or_risk(history):
    req=request();at=entry();near,far,_=expiry_pair(history,at.date(),req)
    before=select_legs(history,at,'bullish',near,far,'diagonal',req)
    ds=history.model_copy(update={'options':[b.model_copy(update={'open':1000,'close':1000,'high':1000,'low':1000}) if b.timestamp>=at else b for b in history.options]})
    after=select_legs(ds,at,'bullish',near,far,'diagonal',req)
    assert before==after
    assert stress_risk(before[0],25000,at,'diagonal',req)==stress_risk(after[0],25000,at,'diagonal',req)


def test_range_qualification_ignores_later_breakout_but_requires_full_opening_history(history):
    req=request('range');at=entry()
    ds=history.model_copy(update={'spot':[b.model_copy(update={'high':27000,'close':27000}) if b.timestamp>=at else b for b in history.spot]})
    assert signal(ds,at.date(),req)==signal(history,at.date(),req)
    assert signal(ds,at.date(),req)[0]==at
    ds.spot=[b for b in ds.spot if b.timestamp!=at.replace(hour=9,minute=16)]
    with pytest.raises(ValueError,match='every completed'):signal(ds,at.date(),req)


def test_range_rejection_uses_entry_time_thresholds(history):
    req=request('range');req.range_max_width_pct=.01
    at,audit=signal(history,entry().date(),req)
    assert at is None and audit['stage']=='range_rejected'


def test_missing_or_ambiguous_expiry_never_falls_back(history):
    req=request();ds=history.model_copy(update={'options':[b for b in history.options if b.expiry==date(2026,12,1)]})
    with pytest.raises(ValueError,match='exactly two'):expiry_pair(ds,entry().date(),req)
    req.expiry_pairs=[ExpiryPair(session=entry().date(),near='2026-12-01',far='2026-12-08')]
    pair=expiry_pair(ds,entry().date(),req)
    with pytest.raises(ValueError,match='No synchronized'):select_legs(ds,entry(),'bullish',*pair[:2],'diagonal',req)


@pytest.mark.parametrize('kind',['credit_spread','diagonal','double_calendar','iron_condor'])
def test_real_candle_cash_accounting_and_common_exits(history,kind):
    req=request();req.settings.fee_per_order=20;req.settings.turnover_cost_bps=10
    at=entry();pair=expiry_pair(history,at.date(),req)
    audit=dict(bias='bullish',mode='price_action',stage='confirmed')
    d=replay(history,at.date(),at,audit,pair,kind,req)
    assert d['status']=='closed' and d['entry_time'][11:19]=='10:15:01' and d['exit_time'][11:16]=='10:20'
    assert d['pnl']==pytest.approx(sum(l['gross_pnl'] for l in d['legs'])-d['fees'],abs=.011)
    assert d['risk_allocation']['planned_loss_allowance']<=req.risk_budget
    assert d['quantity']%65==0 and d['exit_rules']==dict(stop_cash=5000,target_cash=1250,adjustments=False)
    assert len(d['intraday_curve'])==6


def test_missing_one_far_expiry_minute_is_error_not_forward_filled(history):
    req=request('range');at=entry();pair=expiry_pair(history,at.date(),req)
    legs,_=select_legs(history,at,'neutral',*pair[:2],'double_calendar',req)
    key=legs[0]
    ds=history.model_copy(update={'options':[b for b in history.options if not (b.timestamp==at+timedelta(minutes=2) and str(b.expiry)==key['expiry'] and b.strike==key['strike'] and b.option_type==key['option_type'])]})
    with pytest.raises(ValueError,match='Missing synchronized contract candle'):
        replay(ds,at.date(),at,dict(bias='neutral'),pair,'double_calendar',req)


def test_consistent_merges_deduplicate_but_conflicts_fail(history):
    a=entry().date();b=date(2026,11,26)
    merged=merge_history([history,history],a,b)
    assert len(merged.options)==len(history.options)
    bad=history.model_copy(update={'spot':[history.spot[0].model_copy(update={'high':26000})]})
    with pytest.raises(ValueError,match='Conflicting spot'):merge_history([history,bad],a,b)


def test_training_freezes_winner_before_validation_and_same_signal_for_both(history,monkeypatch):
    calls=[]
    def shared_signal(ds,day,req):
        calls.append(day)
        if day<=req.training_end:assert all(b.timestamp.date()<=req.training_end for b in ds.options)
        return datetime.combine(day,time(10,15),IST),dict(bias='bullish',mode='price_action',stage='confirmed')
    monkeypatch.setattr('app.hybrid_research.signal',shared_signal)
    req=request();result=study(history,req);c=result['comparison']
    assert c['status']=='validated' and len(calls)==4
    for phase in ('training','validation'):
        a=c[phase]['credit_spread']['days'];b=c[phase]['diagonal']['days']
        assert [d['entry_time'] for d in a]==[d['entry_time'] for d in b]
    assert len(result['days'])==1 and result['days'][0]['date']=='2026-11-26'
    changed=history.model_copy(update={'options':[b.model_copy(update={'open':b.open*3,'close':b.close*3,'high':b.high*3,'low':b.low*3}) if b.timestamp.date()>req.training_end else b for b in history.options]})
    other=study(changed,req)['comparison']
    assert other['training']==c['training'] and other['winner']==c['winner']


def test_range_study_remains_separate_and_missing_data_blocks_validation(history):
    req=request('range');r=study(history,req)
    assert set(r['comparison']['training'])=={'iron_condor','double_calendar'}
    assert r['comparison']['winner'] in ('iron_condor','double_calendar')
    ds=history.model_copy(update={'options':[b for b in history.options if b.expiry==date(2026,12,1)]})
    r=study(ds,req)
    assert r['comparison']['winner'] is None and r['comparison']['validation'] is None
    assert r['metrics']['incomplete']==3


def test_pair_mapping_validation_and_live_engine_rejects_hybrids():
    base=dict(session_date='2026-11-23',expiry_date='2026-12-01',historical_lot_size=65,mapping_confirmed=True,strike_range=3)
    with pytest.raises(ValueError):PairHistoryRequest(near=base,far={**base,'expiry_date':'2026-12-08'})
    good=PairHistoryRequest(near=base,far={**base,'expiry_date':'2026-12-08','expiry_code':2})
    assert good.near.expiry_date<good.far.expiry_date
    with pytest.raises(ValueError):StartRequest(expiry='2026-12-08',settings={'strategy':'diagonal'})


def test_risk_budget_does_not_force_fractional_lots(history):
    req=request();req.risk_budget=100
    with pytest.raises(SkipEntry,match='cannot fund one whole lot'):
        replay(history,entry().date(),entry(),dict(bias='bullish'),expiry_pair(history,entry().date(),req),'diagonal',req)


def test_cross_expiry_lot_mismatch_is_rejected(history):
    req=request();at=entry();pair=expiry_pair(history,at.date(),req)
    ds=history.model_copy(update={'options':[b.model_copy(update={'lot_size':75}) if b.expiry==pair[1] else b for b in history.options]})
    with pytest.raises(ValueError,match='lot sizes must match'):select_legs(ds,at,'bullish',*pair[:2],'diagonal',req)


def test_pair_download_saves_both_expiries_only_after_success(client,history,monkeypatch):
    import time as timer
    c,app=client;seen=[]
    # Inject the broker factory through the closure's Dhan constructor; no network.
    app.state.store.credentials({'client_id':'123','access_token':'test-token-not-real'})
    monkeypatch.setattr('app.main.Dhan',lambda *args,**kwargs:object())
    def download(broker,request,progress,cancel):
        seen.append(request.expiry_date)
        return history.model_copy(update={'spot':[b for b in history.spot if b.timestamp.date()==request.session_date],
            'options':[b for b in history.options if b.timestamp.date()==request.session_date and b.expiry==request.expiry_date]})
    monkeypatch.setattr('app.hybrid_api.download_history',download)
    base=dict(session_date='2026-11-23',expiry_date='2026-12-01',historical_lot_size=65,mapping_confirmed=True,strike_range=3)
    response=c.post('/api/data/dhan-pair',json={'near':base,'far':{**base,'expiry_date':'2026-12-08','expiry_code':2}})
    assert response.status_code==200,response.text
    key=response.json()['id']
    for _ in range(100):
        job=app.state.store.get('job',key)
        if job['status']!='running':break
        timer.sleep(.02)
    assert job['status']=='complete',job
    raw=app.state.store.get('dataset',job['result']['dataset_id'])
    assert {b['expiry'] for b in raw['options']}=={'2026-12-01','2026-12-08'}
    assert len(seen)==2


def test_research_api_job_stores_report_without_changing_settings(client,history):
    import time as timer
    c,app=client;app.state.store.put('dataset','test',history.model_dump(mode='json'))
    before=c.get('/api/state').json()['settings']
    response=c.post('/api/compare-hybrids',json=request('range').model_dump(mode='json'))
    assert response.status_code==200
    key=response.json()['id']
    for _ in range(150):
        job=app.state.store.get('job',key)
        if job['status']!='running':break
        timer.sleep(.02)
    assert job['status']=='complete',job
    result=c.get('/api/backtests/'+job['result']['backtest_id']).json()
    assert result['comparison']['status']=='validated'
    assert c.get('/api/state').json()['settings']==before


def test_coverage_api_and_research_only_route(client,history):
    c,app=client;app.state.store.put('dataset','test',history.model_dump(mode='json'))
    r=c.post('/api/hybrid/coverage',json=request().model_dump(mode='json'))
    assert r.status_code==200 and len(r.json()['sessions'])==4
    assert r.json()['sessions'][0]['expiries']==['2026-12-01','2026-12-08']
    assert '/api/compare-hybrids' in c.get('/api/openapi.json').json()['paths']
    assert 'hybrid-form' in c.get('/').text and c.get('/static/hybrids.js').status_code==200
