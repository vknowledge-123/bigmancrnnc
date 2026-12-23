from datetime import datetime,date,timedelta
from copy import deepcopy
import pytest
from app.models import IST,Bar,Dataset,Settings,SpreadComparisonRequest,BacktestRequest
from app.spread_filters import known_structure,StructureRejected,spread_exposure
from app.delta_selection import choose_delta_legs,historical_delta_legs,live_delta_legs
from app.research_risk import size_for_budget,allowance,RiskBudgetRejected
from app.spread_research import compare_spreads,combine_datasets
from app.backtest import run_backtest
from test_delta_selection import sample
from test_directional_adjustment import fixture,paper_env
from test_api_dhan import client


def full_spot(ds,entry):
    first=entry.replace(hour=9,minute=15)
    old={b.timestamp:b for b in ds.spot}
    ds.spot=[old.get(first+timedelta(minutes=i),Bar(timestamp=first+timedelta(minutes=i),open=25000,high=25001,low=24999,close=25000))
             for i in range(int((entry-first).total_seconds()/60)+4)]


def test_structure_only_closed_complete_minutes(sample):
    ds,req,entry,_=sample;full_spot(ds,entry)
    levels=known_structure(ds.spot,entry)
    for b in ds.spot:
        if b.timestamp>=entry:b.high=90000;b.low=1
    assert known_structure(ds.spot,entry)==levels
    ds.spot.pop(2)
    with pytest.raises(ValueError,match='every completed'):known_structure(ds.spot,entry)


@pytest.mark.parametrize('bias,kind,sign',[('bullish','PE',-1),('bearish','CE',1)])
def test_delta_constraint_selects_safe_candidate_and_mirrors(bias,kind,sign):
    s=Settings(strategy='credit_spread',selection_mode='delta',structure_filter=True)
    candidates=[dict(strike=25000+sign*d,option_type=kind,delta=sign*v) for d,v in [(100,.30),(150,.27),(250,.18)]]
    levels=dict(support=24900,resistance=25100,buffer=0)
    available={(c['strike'],kind) for c in candidates}
    legs,audit=choose_delta_legs(25000,bias,s,candidates,available,levels)
    assert legs[-1]['strike']==25000+sign*150
    assert audit['structure']==levels and audit['exposure']['net_delta'] is not None
    levels['buffer']=100
    with pytest.raises(StructureRejected):choose_delta_legs(25000,bias,s,candidates,available,levels)


def test_historical_filter_and_greeks_share_cutoff(sample):
    ds,req,entry,expiry=sample;full_spot(ds,entry)
    req.settings.structure_filter=True
    original=historical_delta_legs(ds,entry,expiry,'bullish',req.settings)
    for b in ds.spot:
        if b.timestamp>=entry:b.high=50000;b.low=1
    assert historical_delta_legs(ds,entry,expiry,'bullish',req.settings)==original


def test_live_filter_receives_only_completed_structure(sample):
    ds,req,entry,expiry=sample;full_spot(ds,entry)
    req.settings.structure_filter=True;req.settings.strategy='credit_spread'
    class Broker:
        def chain(self,_):return dict(last_price=25000,oc={'24850':{'pe':{'security_id':'1','greeks':{'delta':-.30}}},'24750':{'pe':{'security_id':'2','greeks':{'delta':-.2}}}})
        def spot_history(self,_):return ds.spot
        def resolve(self,legs,_):return [dict(l,security_id='1' if l['strike']==24850 else '2') for l in legs]
    legs,audit=live_delta_legs(Broker(),expiry,'bullish',req.settings,asof=entry+timedelta(seconds=1))
    assert audit['structure']['candles']==10 and audit['exposure']['net_delta']==pytest.approx(.1)


def test_live_rejection_sends_no_orders(tmp_path,monkeypatch):
    ex,b,row,s,now=paper_env(tmp_path)
    row.update(status='armed',legs=[],orders=[],quantity=0,cash=0,fees=0,credit_cash=0,pnl=None)
    row['settings'].update(selection_mode='delta',structure_filter=True)
    def reject(*args,**kwargs):raise StructureRejected('No safe strike')
    monkeypatch.setattr('app.execution.live_delta_legs',reject)
    ex.step(row)
    assert row['status']=='skipped' and row['legs']==[] and row['orders']==[]


def test_risk_sizing_uses_pre_entry_prices_and_whole_lots(sample):
    ds,req,entry,expiry=sample;req.settings.strategy='credit_spread'
    legs,_=historical_delta_legs(ds,entry,expiry,'bullish',req.settings)
    n,a=size_for_budget(ds,entry,expiry,legs,65,req.settings,15000)
    assert 1<=n<=50 and a['planned_loss_allowance']<=15000
    for b in ds.options:
        if b.timestamp>=entry:b.close=9000
    assert size_for_budget(ds,entry,expiry,legs,65,req.settings,15000)==(n,a)
    with pytest.raises(RiskBudgetRejected):size_for_budget(ds,entry,expiry,legs,65,req.settings,1)
    req.settings.directional_adjustment=True
    n2,a2=size_for_budget(ds,entry,expiry,legs,65,req.settings,15000)
    assert n2<=n and a2['adjustment_reserved']


def test_research_budget_skips_entry_without_corrupting_status(sample):
    ds,req,_,_=sample;req.research_risk_budget=1
    result=run_backtest(ds,req)
    assert result['metrics']['skipped']==1 and result['metrics']['incomplete']==0


def test_adjustment_retains_sized_original_lots_and_group_exit():
    ds,req=fixture();req.research_risk_budget=25000
    result=run_backtest(ds,req);day=result['days'][0]
    assert day['status']=='closed' and len(day['baskets'])==2
    assert day['baskets'][0]['quantity']==day['baskets'][1]['quantity']
    assert day['risk_allocation']['lots']==2
    assert len({b['exit_time'] for b in day['baskets']})==1


@pytest.mark.parametrize('target',[20,25,30,50])
def test_all_research_targets_exit_the_combined_book(target):
    ds,req=fixture();req.settings.profit_target_pct=target
    for bar in ds.options:
        if bar.timestamp.strftime('%H:%M')>='10:17' and bar.strike in (25150,24850):
            bar.open=bar.close=bar.high=bar.low=20
    day=run_backtest(ds,req)['days'][0]
    assert day['reason']=='profit_target' and len(day['baskets'])==2
    assert day['exit_time'][11:16]=='10:18'
    assert day['pnl']>=day['credit_cash']*target/100


def research_input():
    ds,req=fixture()
    dataset=Dataset(name='Research fixture',daily=ds.daily,spot=[ds.spot[0].model_copy(update={'timestamp':ds.spot[0].timestamp+timedelta(days=i)}) for i in range(5)],options=[])
    request=SpreadComparisonRequest(dataset_ids=['x'],start_date='2026-11-26',training_end='2026-11-28',end_date='2026-11-30',settings=req.settings)
    return dataset,request


def fake_result(request,net=10,incomplete=0):
    return dict(settings=request.settings.model_dump(),days=[dict(date=str(request.start_date),status='closed',pnl=net,fees=5,quantity=65)],
        equity_curve=[],assumptions=[],metrics=dict(net_pnl=net,trades=1,win_rate=100,max_drawdown=2,profit_factor=None,incomplete=incomplete,skipped=0))


def test_winner_is_frozen_before_holdout_and_baseline_is_prespecified(monkeypatch):
    ds,req=research_input();calls=[]
    def run(dataset,request,**kwargs):
        calls.append(request)
        assert all(request.start_date<=b.timestamp.date()<=request.end_date for b in dataset.spot)
        assert all(b.timestamp.date()<=request.end_date for b in dataset.daily)
        # Training ranks 0.25/20 highest; later prices favor another config.
        net=100-request.settings.near_delta*100-request.settings.profit_target_pct
        if request.start_date>req.training_end:net=-999
        return fake_result(request,net)
    monkeypatch.setattr('app.spread_research.run_backtest',run)
    result=compare_spreads(ds,req);c=result['comparison']
    assert len(calls)==15 and all(r.end_date==req.training_end for r in calls[:13])
    assert c['winner']['near_delta']==.25 and c['winner']['profit_target_pct']==20
    assert calls[13].settings.near_delta==.25 and calls[13].settings.profit_target_pct==20
    assert calls[14].settings.near_delta==.30 and calls[14].settings.profit_target_pct==50
    assert not calls[14].settings.structure_filter
    assert all(r.research_risk_budget==15000 and r.settings.wing_width==100 for r in calls)
    assert req.settings.near_delta==.30 and req.settings.structure_filter is False


def test_incomplete_training_never_wins_and_no_holdout_when_all_missing(monkeypatch):
    ds,req=research_input();calls=[]
    def run(dataset,request,**kwargs):calls.append(request);return fake_result(request,999,1)
    monkeypatch.setattr('app.spread_research.run_backtest',run)
    c=compare_spreads(ds,req)['comparison']
    assert c['winner'] is None and len(calls)==13
    assert all(not r['eligible'] for r in c['candidates'])


def test_merge_rejects_duplicate_sessions_and_requires_later_dates():
    ds,req=research_input()
    assert len(combine_datasets([ds],req).spot)==5
    with pytest.raises(ValueError,match='Overlapping'):combine_datasets([ds,ds],req)
    with pytest.raises(ValueError):SpreadComparisonRequest(**{**req.model_dump(),'training_end':req.end_date})


def test_comparison_api_validates_before_start_and_settings_roundtrip(client):
    c,app=client
    ds,req=research_input();app.state.store.put('dataset','x',ds.model_dump(mode='json'))
    bad=req.model_dump(mode='json');bad['dataset_ids']=['x','x']
    assert c.post('/api/compare-spreads',json=bad).status_code==422
    settings=c.get('/api/state').json()['settings'];settings.update(selection_mode='delta',structure_filter=True,structure_buffer=25)
    assert c.post('/api/settings',json=settings).status_code==200
    assert c.get('/api/state').json()['settings']['structure_buffer']==25
    assert 'spread-research-form' in c.get('/').text


def test_unknown_hedge_delta_does_not_report_short_only_exposure():
    assert spread_exposure([dict(side=-1,selected_delta=.3),dict(side=1)],65)['net_delta'] is None
