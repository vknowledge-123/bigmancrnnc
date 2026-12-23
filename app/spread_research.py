"""Prespecified delta/exit grid with a chronological, winner-only holdout."""
from .models import Dataset,Settings,BacktestRequest
from .backtest import run_backtest


def combine_datasets(datasets,request):
    daily={};spot=[];options=[];owners={};sources=[];coverage={}
    for dataset in datasets:
        days={b.timestamp.date() for b in dataset.spot if request.start_date<=b.timestamp.date()<=request.end_date}
        if not days:continue
        if dataset.source=='demo':raise ValueError('Research requires real history; demo datasets are excluded')
        for day in days:
            if day in owners:raise ValueError(f'Overlapping session {day}: choose one dataset per session/expiry')
            owners[day]=dataset.name
            expiries={b.expiry for b in dataset.options if b.timestamp.date()==day}
            if len(expiries)>1:raise ValueError(f'{day}: select history containing a single verified expiry')
            if dataset.source=='dhan_fixed' and dataset.options and dataset.metadata.get('selection_mode')!='delta':
                raise ValueError(f'{day}: point-selected fixed history cannot support delta comparison; download delta candidates')
            coverage[str(day)]=dict(dataset=dataset.name,source=dataset.source,expiry=str(next(iter(expiries))) if expiries else None)
        for bar in dataset.daily:
            if bar.timestamp in daily and bar!=daily[bar.timestamp]:raise ValueError('Conflicting Nifty daily candles across datasets')
            daily[bar.timestamp]=bar
        spot.extend(b for b in dataset.spot if b.timestamp.date() in days)
        options.extend(b for b in dataset.options if b.timestamp.date() in days)
        sources.append(dataset.name)
    train=sorted(d for d in owners if d<=request.training_end)
    valid=sorted(d for d in owners if d>request.training_end)
    if len(train)<3 or not valid:raise ValueError('Select at least three training sessions and one later validation session')
    return Dataset(name='Intraday spread comparison',source='csv',daily=sorted(daily.values(),key=lambda b:b.timestamp),
                   spot=spot,options=options,metadata={'research_sources':sources,'session_coverage':coverage})


def statistics(result,budget):
    closed=[d for d in result['days'] if d['status']=='closed']
    deltas=[]
    for day in closed:
        for basket in day.get('baskets',[day]):
            delta=basket.get('exposure',{}).get('net_delta')
            if delta is not None:deltas.append(abs(delta))
    return dict(**result['metrics'],costs=round(sum(d.get('fees',0) for d in closed),2),
        return_on_budget_pct=round(result['metrics']['net_pnl']/budget*100,3),
        mean_abs_entry_spread_delta=sum(deltas)/len(deltas) if deltas else None,
        mean_unused_budget=round(sum(d.get('risk_allocation',{}).get('unused_budget',budget) for d in closed)/len(closed),2) if closed else None,
        sessions=[{k:d.get(k) for k in ('date','status','pnl','reason','quantity','risk_allocation')} for d in result['days']])


def compare_spreads(dataset,request,progress=lambda *a:None,cancelled=lambda:False):
    common=request.settings.model_dump()
    common.update(strategy='credit_spread',selection_mode='delta',wing_width=100)
    grid=[dict(near_delta=d,profit_target_pct=p,structure_filter=True) for d in (.25,.30,.35) for p in (20,25,30,50)]
    # Unfiltered 0.30/50 reference measures the effect of the new structure rule.
    baseline=dict(near_delta=.30,profit_target_pct=50,structure_filter=False)
    grid.append(baseline)
    candidates=[];configs={};train_days=sorted({b.timestamp.date() for b in dataset.spot if request.start_date<=b.timestamp.date()<=request.training_end})
    valid_days=sorted({b.timestamp.date() for b in dataset.spot if request.training_end<b.timestamp.date()<=request.end_date})
    if len(train_days)<3 or not valid_days:raise ValueError('Need at least three training sessions and one later validation session')
    def run(config,start,end):
        if cancelled():raise ValueError('Comparison cancelled')
        partition=dataset.model_copy(update={
            'spot':[b for b in dataset.spot if start<=b.timestamp.date()<=end],
            'options':[b for b in dataset.options if start<=b.timestamp.date()<=end],
            'daily':[b for b in dataset.daily if b.timestamp.date()<=end]})
        return run_backtest(partition,BacktestRequest(dataset_id='research',start_date=start,end_date=end,
            settings=config,research_risk_budget=request.risk_budget),cancelled=cancelled)
    for i,params in enumerate(grid):
        config=Settings.model_validate({**common,**params});key=f'{params["near_delta"]:.2f}/{params["profit_target_pct"]}/{"filtered" if params["structure_filter"] else "baseline"}'
        progress(i,15,'Training '+key)
        result=run(config,request.start_date,request.training_end);stats=statistics(result,request.risk_budget)
        candidates.append(dict(id=key,**params,**stats,eligible=stats['incomplete']==0 and stats['trades']>0))
        configs[key]=config
    eligible=[c for c in candidates if c['eligible'] and c['structure_filter']]
    winner=max(eligible,key=lambda c:(c['net_pnl'],-c['max_drawdown'],-abs(c['near_delta']-.30),c['profit_target_pct'])) if eligible else None
    audit=dict(kind='intraday_spreads',training_start=str(train_days[0]),training_end=str(train_days[-1]),
        validation_start=str(valid_days[0]),validation_end=str(valid_days[-1]),risk_budget=request.risk_budget,
        candidates=candidates,winner=winner,baseline_training=candidates[-1],coverage=dataset.metadata.get('session_coverage'),
        selection='Highest training net P&L among filtered candidates with zero incomplete sessions and at least one trade; then lower drawdown, delta closest to 0.30, higher target.',
        note='Only the frozen training winner and prespecified unfiltered baseline are evaluated later. No settings are applied automatically. Previously inspected dates are not truly untouched; repeated tuning reuses the holdout.',
        sizing='Same rupee budget, whole lots sized from prior-minute prices; costs and one possible adjustment reserved. Actual deployed risk differs after lot rounding. A planned allowance is not a guaranteed loss cap.',
        warnings=['Small samples cannot establish profitability. Include all sessions and losing days, not a selection of winners.',
                  'Historical deltas and costs are estimates. No fill at +1 second can be proven from minute data.'])
    if not winner:
        missing_dates={d['date'] for candidate in candidates for d in candidate['sessions'] if d['status']=='incomplete'}
        audit['status']='no_eligible_winner'
        progress(15,15,'Training finished with no eligible winner; validation not run')
        return dict(settings=Settings.model_validate(common).model_dump(),dataset_name=dataset.name,source=dataset.source,
            start_date=str(valid_days[0]),end_date=str(valid_days[-1]),days=[],equity_curve=[],assumptions=[],comparison=audit,
            metrics=dict(net_pnl=0,trades=0,win_rate=0,max_drawdown=0,profit_factor=None,incomplete=len(missing_dates),skipped=0))
    progress(13,15,'Validating frozen training winner')
    result=run(configs[winner['id']],valid_days[0],request.end_date)
    audit['validation']=statistics(result,request.risk_budget)
    progress(14,15,'Validating prespecified baseline')
    baseline_result=run(configs[candidates[-1]['id']],valid_days[0],request.end_date)
    audit['baseline_validation']=statistics(baseline_result,request.risk_budget)
    audit['validation_complete']=result['metrics']['incomplete']==0 and baseline_result['metrics']['incomplete']==0
    audit['status']='validated' if audit['validation_complete'] else 'validation_incomplete'
    result['comparison']=audit
    progress(15,15,'Comparison complete; saved settings unchanged')
    return result
