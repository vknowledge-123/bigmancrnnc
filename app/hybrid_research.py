"""Multi-expiry intraday research. Actual candles price every fill and mark.

Black-Scholes is used ONLY for pre-entry selection and planned stress risk.
No model price, forward fill or neighbouring strike replaces missing history.
"""
from datetime import datetime,time,timedelta
from math import floor
from .models import Dataset,IST
from .nifty_bias import replay_entry
from .spread_filters import known_structure,spread_exposure
from .delta_selection import estimate_delta,bs_price_delta
from .strategy import fill_price,trading_cost


class SkipEntry(ValueError):pass


LABELS={'credit_spread':'Directional credit spread','diagonal':'Directional diagonal',
        'double_calendar':'Double calendar','iron_condor':'Iron condor (range benchmark)'}


def merge_history(datasets,start,end):
    groups={k:{} for k in ('daily','spot','options')};sources=[]
    for ds in datasets:
        if ds.source=='demo':raise ValueError('Hybrid research requires market history, not demo data')
        sources.append(dict(name=ds.name,source=ds.source,expiry_mapping=ds.metadata.get('expiry_mapping')))
        for kind in groups:
            for b in getattr(ds,kind):
                if kind!='daily' and not start<=b.timestamp.date()<=end:continue
                if kind=='daily' and b.timestamp.date()>end:continue
                key=b.timestamp.date() if kind=='daily' else b.timestamp
                if kind=='options':key=(b.timestamp,b.expiry,b.strike,b.option_type)
                prior=groups[kind].get(key)
                if prior is not None and prior!=b:raise ValueError(f'Conflicting {kind} history at {key}; choose consistent datasets')
                groups[kind][key]=b
    # Each input has already passed Dataset validation; avoid the import-size
    # ceiling when combining several individually validated sessions in memory.
    return Dataset.model_construct(name='Cross-expiry intraday research',source='csv',
        **{k:sorted(v.values(),key=lambda b:b.timestamp) for k,v in groups.items()},metadata={'sources':sources})


def expiry_coverage(ds):
    days=sorted({b.timestamp.date() for b in ds.spot})
    return [dict(session=str(day),expiries=sorted({str(b.expiry) for b in ds.options if b.timestamp.date()==day and b.expiry>=day})) for day in days]


def signal(ds,day,req):
    if req.mode=='directional':
        s=req.settings.model_copy(update={'entry_confirmation':'price_action','directional_adjustment':False})
        return replay_entry(ds.spot,ds.daily,day,s)
    at=datetime.combine(day,time.fromisoformat(req.range_entry_time),IST)
    levels=known_structure(ds.spot,at)
    bars=sorted((b for b in ds.spot if b.timestamp.date()==day and time(9,15)<=b.timestamp.time() and b.timestamp<at),key=lambda b:b.timestamp)
    opening=bars[0].open;last=bars[-1].close
    width=(levels['resistance']-levels['support'])/opening*100
    drift=abs(last-opening)/opening*100
    path=abs(bars[0].close-opening)+sum(abs(b.close-a.close) for a,b in zip(bars,bars[1:]))
    efficiency=abs(last-opening)/path if path else 0
    accepted=width<=req.range_max_width_pct and drift<=req.range_max_drift_pct and efficiency<=req.range_max_efficiency
    audit=dict(mode='range_observation',bias='neutral',stage='confirmed' if accepted else 'range_rejected',signal_time=at.isoformat(),
        range_width_pct=width,drift_pct=drift,efficiency=efficiency,levels=levels,
        thresholds=dict(width_pct=req.range_max_width_pct,drift_pct=req.range_max_drift_pct,efficiency=req.range_max_efficiency),
        reason='Range-qualified using completed candles only' if accepted else 'Entry-time range criteria not met')
    return (at if accepted else None),audit


def expiry_pair(ds,day,req):
    explicit=next((p for p in req.expiry_pairs if p.session==day),None)
    available=sorted({b.expiry for b in ds.options if b.timestamp.date()==day and b.expiry>=day})
    if explicit:return explicit.near,explicit.far,'explicit_session_mapping'
    if len(available)!=2:raise ValueError(f'{day}: need exactly two cached expiries or an explicit near/far pair; found {len(available)}')
    return *available,'two_cached_expiries'


def select_legs(ds,at,bias,near,far,kind,req):
    stamp=at-timedelta(minutes=1)
    spot_rows=[b for b in ds.spot if b.timestamp==stamp]
    if len(spot_rows)!=1:raise ValueError('Previous completed Nifty minute missing')
    spot=spot_rows[0].close
    index={(b.expiry,b.strike,b.option_type):b for b in ds.options if b.timestamp==stamp}
    def leg(expiry,strike,option_type,side,role):
        bar=index.get((expiry,strike,option_type))
        if bar is None:raise ValueError(f'Missing synchronized pre-entry contract: {stamp:%H:%M} {expiry} {strike}{option_type}')
        delta,iv=estimate_delta(spot,strike,bar.close,expiry,at,option_type,req.settings)
        return dict(role=role,expiry=str(expiry),strike=strike,option_type=option_type,side=side,
                    entry_delta=delta,entry_iv_pct=iv*100,lot_size=bar.lot_size,reference_price=bar.close)
    def choose(expiry,option_type,target,otm,side,role):
        pool=[]
        for (exp,k,t),b in index.items():
            if exp!=expiry or t!=option_type:continue
            if abs(k-spot)>req.settings.delta_scan_distance:continue
            if otm and not (k>spot if t=='CE' else k<spot):continue
            if not otm and not (k<spot if t=='CE' else k>spot):continue
            try:l=leg(exp,k,t,side,role)
            except ValueError:continue
            if abs(abs(l['entry_delta'])-target)<=req.delta_tolerance+1e-9:pool.append(l)
        if not pool:raise ValueError(f'No synchronized {expiry} {option_type} candidates within {target:.2f} delta tolerance; broaden history')
        return min(pool,key=lambda l:(abs(abs(l['entry_delta'])-target),abs(l['entry_delta']),l['strike']))
    legs=[]
    if kind=='diagonal':
        t='CE' if bias=='bullish' else 'PE'
        short=choose(near,t,req.short_delta,True,-1,'near_short')
        long=choose(far,t,req.long_delta,False,1,'far_long')
        if not (long['strike']<short['strike'] if t=='CE' else long['strike']>short['strike']):raise SkipEntry('Diagonal strikes do not provide the specified directional geometry')
        legs=[long,short]
    else:
        types=('PE','CE') if kind in ('double_calendar','iron_condor') else ('PE',) if bias=='bullish' else ('CE',)
        for t in types:
            short=choose(near,t,req.short_delta,True,-1,'short_'+t)
            strike=short['strike'] if kind=='double_calendar' else short['strike']+(-req.wing_width if t=='PE' else req.wing_width)
            long=leg(far if kind=='double_calendar' else near,strike,t,1,'long_'+t)
            legs.extend([long,short])
    if len({l['lot_size'] for l in legs})!=1 or legs[0]['lot_size']<=1:raise ValueError('Historical lot sizes must match across every leg and expiry')
    net=-sum(l['side']*fill_price(l['reference_price'],l['side']>0,req.settings) for l in legs)
    if kind in ('credit_spread','iron_condor') and not req.settings.min_credit<=net<req.wing_width:
        raise SkipEntry('Pre-entry net credit outside configured bounds')
    if kind in ('diagonal','double_calendar') and net>=0:raise SkipEntry('Research requires a net-debit diagonal/calendar')
    return legs,dict(method='estimated_black_scholes',asof=at.isoformat(),candle_start=stamp.isoformat(),selection_spot=spot,
                    short_delta=req.short_delta,long_delta=req.long_delta if kind=='diagonal' else None)


def stress_risk(legs,spot,at,kind,req):
    """Finite scenario allowance, not a mathematical cross-expiry max loss."""
    s=req.settings.model_copy(update={'fee_per_order':0})
    entry={l['role']:fill_price(l['reference_price'],l['side']>0,s) for l in legs}
    cash=-sum(l['side']*entry[l['role']] for l in legs)
    entry_cost=sum(trading_cost(p,1,s) for p in entry.values())
    exit_at=datetime.combine(at.date(),time.fromisoformat(s.exit_time),IST)
    a=req.stress_spot_pct/100;v=req.stress_iv_pct/100
    expiries=sorted({l['expiry'] for l in legs});worst=0.;scenario=None
    for mark_at in (at,exit_at):
        for move in (-a,-a/2,0,a/2,a):
            for near_v in (max(.01,1-v),1,1+v):
                for far_v in (max(.01,1-v),1,1+v):
                    value=0.;cost=entry_cost
                    for l in legs:
                        years=(datetime.fromisoformat(l['expiry']+'T15:30:00+05:30')-mark_at).total_seconds()/(365*86400)
                        if years<=0:raise ValueError('Square-off must precede the near expiry settlement time')
                        iv=l['entry_iv_pct']/100*(near_v if l['expiry']==expiries[0] else far_v)
                        p=bs_price_delta(spot*(1+move),l['strike'],years,iv,s.historical_rate_pct/100,s.historical_yield_pct/100,l['option_type'])[0]
                        p=fill_price(p,l['side']<0,s);value+=l['side']*p;cost+=trading_cost(p,1,s)
                    loss=-(cash+value-cost)
                    if loss>worst:worst=loss;scenario=dict(time=mark_at.isoformat(),spot_move_pct=move*100,near_iv_factor=near_v,far_iv_factor=far_v)
    # Debit floor for calendars/diagonals; known expiry-loss floor for verticals.
    floor_loss=max(0,-cash) if kind in ('diagonal','double_calendar') else req.wing_width-cash
    floor_loss+=entry_cost+sum(trading_cost(p,1,s) for p in entry.values())+len(legs)*s.slippage_points
    return max(worst,floor_loss,.01),dict(method='pre_entry_stress_with_debit_or_vertical_loss_floor',
        worst_scenario=scenario,stress_spot_pct=req.stress_spot_pct,stress_iv_pct=req.stress_iv_pct,
        floor_per_unit=floor_loss,note='Finite spot/IV scenarios and estimated costs; not guaranteed maximum loss or broker margin. IVs are independently shocked by expiry.')


def replay(ds,day,entry,audit,pair,kind,req,cancelled=lambda:False):
    near,far,mapping=pair
    legs,selection=select_legs(ds,entry,audit['bias'],near,far,kind,req)
    unit_risk,risk_audit=stress_risk(legs,selection['selection_spot'],entry,kind,req)
    lot=legs[0]['lot_size'];fixed=2*len(legs)*req.settings.fee_per_order
    lots=min(50,floor((req.risk_budget-fixed)/(unit_risk*lot)))
    if lots<1:raise SkipEntry(f'Planned stress-risk budget INR {req.risk_budget:.2f} cannot fund one whole lot (estimated allowance INR {unit_risk*lot+fixed:.2f})')
    quantity=lot*lots;planned=quantity*unit_risk+fixed
    if planned>req.settings.capital_limit:raise SkipEntry('Planned risk exceeds saved capital limit')
    index={(b.timestamp,str(b.expiry),b.strike,b.option_type):b for b in ds.options if b.timestamp.date()==day}
    def rows(stamp):
        output={}
        for l in legs:
            b=index.get((stamp,l['expiry'],l['strike'],l['option_type']))
            if b is None:raise ValueError(f'Missing synchronized contract candle: {stamp:%H:%M} {l["expiry"]} {l["strike"]}{l["option_type"]}')
            if b.lot_size!=lot:raise ValueError('Historical lot size changed during trade')
            output[l['role']]=b
        return output
    initial=rows(entry);s=req.settings
    prices={l['role']:fill_price(initial[l['role']].open,l['side']>0,s) for l in legs}
    # Adverse movement since the sizing snapshot cannot silently exceed budget.
    deterioration=sum(l['side']*(prices[l['role']]-fill_price(l['reference_price'],l['side']>0,s)) for l in legs)*quantity
    deterioration+=sum(trading_cost(prices[l['role']],quantity,s)-trading_cost(fill_price(l['reference_price'],l['side']>0,s),quantity,s) for l in legs)
    if planned+max(0,deterioration)>req.risk_budget:raise SkipEntry('Entry price deterioration exceeds reserved risk budget')
    credit=-sum(l['side']*prices[l['role']] for l in legs)
    if kind in ('credit_spread','iron_condor') and not s.min_credit<=credit<req.wing_width:raise SkipEntry('Entry credit outside bounds')
    if kind in ('diagonal','double_calendar') and credit>=0:raise SkipEntry('Entry is not a debit')
    if max(0,-credit)*quantity>s.capital_limit:raise SkipEntry('Entry debit exceeds saved capital limit')
    fees=sum(trading_cost(p,quantity,s) for p in prices.values());cash=credit*quantity-fees
    stop_cash=min(req.risk_budget,s.max_daily_loss);target_cash=stop_cash*req.profit_target_r
    cutoff=datetime.combine(day,time.fromisoformat(s.exit_time),IST)
    stamp=entry;pending=None;path=[]
    while stamp<=cutoff:
        if cancelled():raise ValueError('Research cancelled')
        bars=rows(stamp);reason='square_off' if stamp==cutoff else pending
        exits={l['role']:fill_price(getattr(bars[l['role']],'open' if reason else 'close'),l['side']<0,s) for l in legs}
        exit_fees=sum(trading_cost(p,quantity,s) for p in exits.values())
        net=cash+sum(l['side']*exits[l['role']]*quantity for l in legs)-exit_fees
        observed=stamp if reason else stamp+timedelta(minutes=1)
        path.append(dict(time=observed.isoformat(),bar_time=stamp.isoformat(),kind='exit_open' if reason else 'minute_close',pnl=round(net,2),
                         gross_pnl=round(net+fees+exit_fees,2),fees=round(fees+exit_fees,2)))
        if reason:
            fills=[dict(l,entry=prices[l['role']],exit=exits[l['role']],quantity=quantity,
                        gross_pnl=l['side']*(exits[l['role']]-prices[l['role']])*quantity) for l in legs]
            return dict(date=str(day),status='closed',pnl=round(net,2),reason=reason,bias=audit['bias'],strategy=kind,strategy_name=LABELS[kind],
                entry_confirmation=audit,entry_time=(entry+timedelta(seconds=1)).isoformat(),entry_price_bar_time=entry.isoformat(),
                entry_fill_model='minute_open_proxy',exit_time=stamp.isoformat(),expiry=str(near),far_expiry=str(far),expiry_mapping=mapping,
                quantity=quantity,lot_size=lot,credit_cash=credit*quantity,fees=round(fees+exit_fees,2),legs=fills,selection=selection,
                entry_greeks={'method':'per_leg_expiry'},exposure=spread_exposure(legs,quantity),intraday_curve=path,
                exit_rules=dict(stop_cash=stop_cash,target_cash=target_cash,adjustments=False),
                risk_allocation=dict(budget=req.risk_budget,lots=lots,planned_loss_allowance=round(planned,2),unused_budget=round(req.risk_budget-planned,2),**risk_audit))
        pending='stop_loss' if net<=-stop_cash else 'profit_target' if net>=target_cash else None
        stamp+=timedelta(minutes=1)
    raise ValueError('No exit observation')


def summarize(days):
    total=0.;peak=0.;dd=0.;curve=[];closed=[d for d in days if d['status']=='closed']
    for d in closed:
        for p in d['intraday_curve']:
            equity=total+p['pnl'];peak=max(peak,equity);dd=max(dd,peak-equity);curve.append(dict(time=p['time'],equity=round(equity,2)))
        total+=d['pnl']
    wins=[d['pnl'] for d in closed if d['pnl']>0];losses=[d['pnl'] for d in closed if d['pnl']<0]
    return dict(net_pnl=round(total,2),trades=len(closed),win_rate=100*len(wins)/len(closed) if closed else 0,max_drawdown=round(dd,2),
        profit_factor=sum(wins)/abs(sum(losses)) if losses else None,costs=round(sum(d['fees'] for d in closed),2),
        expectancy=round(total/len(closed),2) if closed else None,
        incomplete=sum(d['status']=='incomplete' for d in days),skipped=sum(d['status']=='skipped' for d in days)),curve


def study(ds,req,progress=lambda *a:None,cancelled=lambda:False):
    days=sorted({b.timestamp.date() for b in ds.spot if req.start_date<=b.timestamp.date()<=req.end_date})
    train=[d for d in days if d<=req.training_end];valid=[d for d in days if d>req.training_end]
    if len(train)<3 or not valid:raise ValueError('Need at least three training sessions and one later validation session')
    kinds=['credit_spread','diagonal'] if req.mode=='directional' else ['iron_condor','double_calendar']
    def phase(dates):
        partition=ds.model_copy(update={'spot':[b for b in ds.spot if b.timestamp.date() in dates],
            'options':[b for b in ds.options if b.timestamp.date() in dates], 'daily':[b for b in ds.daily if b.timestamp.date()<=dates[-1]]})
        results={k:[] for k in kinds}
        for day in dates:
            if cancelled():raise ValueError('Research cancelled')
            progress(days.index(day),len(days),f'{req.mode} paired replay {day}')
            try:
                at,audit=signal(partition,day,req)
                if at is None:
                    for k in kinds:results[k].append(dict(date=str(day),status='skipped',pnl=None,reason=audit.get('reason','No confirmation'),entry_confirmation=audit))
                    continue
                pair=expiry_pair(partition,day,req)
            except ValueError as exc:
                for k in kinds:results[k].append(dict(date=str(day),status='incomplete',pnl=None,reason=str(exc)))
                continue
            for k in kinds:
                try:d=replay(partition,day,at,audit,pair,k,req,cancelled)
                except SkipEntry as exc:d=dict(date=str(day),status='skipped',pnl=None,reason=str(exc),entry_confirmation=audit)
                except ValueError as exc:
                    if cancelled():raise
                    d=dict(date=str(day),status='incomplete',pnl=None,reason=str(exc),entry_confirmation=audit)
                results[k].append(d)
        return {k:dict(name=LABELS[k],days=v,metrics=summarize(v)[0]) for k,v in results.items()}
    training=phase(train)
    complete=all(v['metrics']['incomplete']==0 and v['metrics']['trades']>=req.min_training_trades for v in training.values())
    winner=max(kinds,key=lambda k:(training[k]['metrics']['net_pnl'],-training[k]['metrics']['max_drawdown'],-kinds.index(k))) if complete else None
    validation=phase(valid) if winner else None
    selected=validation[winner]['days'] if validation else []
    metrics,curve=summarize(selected)
    if not winner:metrics['incomplete']=len({d['date'] for v in training.values() for d in v['days'] if d['status']=='incomplete'})
    status=('no_eligible_winner' if not winner else
            'validation_incomplete' if any(v['metrics']['incomplete'] for v in validation.values()) else
            'validation_no_trades' if any(v['metrics']['trades']==0 for v in validation.values()) else 'validated')
    audit=dict(kind='hybrid',mode=req.mode,status=status,winner=winner,training=training,validation=validation,
        training_start=str(train[0]),training_end=str(train[-1]),validation_start=str(valid[0]),validation_end=str(valid[-1]),
        risk_budget=req.risk_budget,coverage=expiry_coverage(ds),request=req.model_dump(mode='json'),
        selection='Both prespecified strategies need complete training coverage and the minimum trade count. Highest training net P&L wins; lower drawdown breaks ties. Both are then evaluated on later sessions without retuning.',
        note='Separate range and directional studies are not ranked against each other. Previously inspected dates are not untouched. No live settings change.')
    progress(len(days),len(days),'Research complete; '+status)
    return dict(dataset_name=ds.name,source='csv',settings=req.settings.model_dump(),days=selected,metrics=metrics,equity_curve=curve,
        start_date=str(valid[0]),end_date=str(valid[-1]),comparison=audit,assumptions=[
            'Research only. Directional candidates share one Nifty price-action signal; range candidates share the same fixed-time range qualification. No adjustments or repeated entries.',
            'Short delta 0.30 and long delta 0.60 are editable. Only previous completed minute prices select fixed contracts; every leg retains its own expiry.',
            'Every mark and fill requires synchronized exact-contract OHLC. Missing bars remain incomplete; models never fill historical gaps.',
            'Sizing uses finite spot and independently shocked expiry IV scenarios, with debit/vertical-loss floors and estimated costs. This is planned risk, not guaranteed maximum loss or margin.',
            'Whole lots leave unequal unused risk budget. Entry deterioration can skip a trade. Actual net loss can exceed planned risk due to gaps and model error.',
            'Both candidates use the same fixed rupee stop: min(research budget, saved daily-loss limit). Net target is an editable multiple of that stop. Saved credit-percentage targets are not used.',
            'All legs close together. Signals use completed candles; +1 second entry uses minute open plus slippage as a proxy. Stops/targets use minute close, exiting at next minute open.',
            'Fees and turnover costs are estimates; historical bid/ask, execution sequencing and margin are not reconstructed. Range qualification uses only observations available at entry, not a full-day label.',
            'Eligibility requires complete training data for both strategies. Missing validation data invalidates the comparison. Small samples and repeated holdout inspection cannot establish profitability.'])
