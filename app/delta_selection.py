"""Live broker Greeks and explicitly estimated historical European option deltas."""
import math
from datetime import date, datetime, time, timedelta

from .models import IST, Settings
from .spread_filters import known_structure, allowed_strike, StructureRejected, spread_exposure


class DeltaSelectionError(ValueError):
    pass


def normal(x):
    return (1+math.erf(x/math.sqrt(2)))/2


def bs_price_delta(spot,strike,years,vol,rate,dividend,kind):
    d1=(math.log(spot/strike)+(rate-dividend+vol*vol/2)*years)/(vol*math.sqrt(years))
    d2=d1-vol*math.sqrt(years)
    s=spot*math.exp(-dividend*years); k=strike*math.exp(-rate*years)
    if kind=='CE': return s*normal(d1)-k*normal(d2),math.exp(-dividend*years)*normal(d1)
    return k*normal(-d2)-s*normal(-d1),-math.exp(-dividend*years)*normal(-d1)


def estimate_delta(spot,strike,premium,expiry,asof,kind,settings):
    years=(datetime.combine(expiry,time(15,30),IST)-asof).total_seconds()/(365*86400)
    if years<=0 or min(spot,strike,premium)<=0: raise ValueError('Invalid historical delta inputs')
    rate=settings.historical_rate_pct/100; dividend=settings.historical_yield_pct/100
    lo,hi=0.0001,5.0
    low=bs_price_delta(spot,strike,years,lo,rate,dividend,kind)[0]
    high=bs_price_delta(spot,strike,years,hi,rate,dividend,kind)[0]
    if not low+1e-7<premium<high-1e-7:
        raise ValueError('Historical premium has no valid implied-volatility solution')
    for _ in range(70):
        mid=(lo+hi)/2
        if bs_price_delta(spot,strike,years,mid,rate,dividend,kind)[0]<premium: lo=mid
        else: hi=mid
    vol=(lo+hi)/2
    return bs_price_delta(spot,strike,years,vol,rate,dividend,kind)[1],vol


def add_entry_greeks(dataset,result):
    """Annotate saved/new fills without changing selection, prices or performance."""
    settings=Settings.model_validate(result['settings'])
    spot={b.timestamp:b for b in dataset.spot}
    options={(b.timestamp,b.expiry,b.strike,b.option_type):b for b in dataset.options}
    for day in result['days']:
        if not day.get('legs') or not day.get('entry_time'): continue
        entry=datetime.fromisoformat(day.get('entry_price_bar_time',day['entry_time']))
        stamp=entry-timedelta(minutes=1);expiry=date.fromisoformat(day['expiry'])
        context=dict(method='estimated_black_scholes',asof=entry.isoformat(),candle_start=stamp.isoformat(),
            rate_pct=settings.historical_rate_pct,yield_pct=settings.historical_yield_pct,
            spot=spot[stamp].close if stamp in spot else None)
        day['entry_greeks']=context
        for leg in day['legs']:
            leg['entry_delta']=None;leg['entry_iv_pct']=None
            candle=options.get((stamp,expiry,leg['strike'],leg['option_type']))
            if stamp not in spot or candle is None:
                leg['entry_greeks_issue']='Previous-minute spot or exact-contract candle is missing'
                continue
            try:
                delta,iv=estimate_delta(spot[stamp].close,leg['strike'],candle.close,expiry,entry,leg['option_type'],settings)
            except ValueError as exc:
                leg['entry_greeks_issue']=str(exc)
                continue
            leg.update(entry_delta=delta,entry_iv_pct=iv*100)
            leg.pop('entry_greeks_issue',None)
        day['exposure']=spread_exposure(day['legs'],day.get('quantity',1))
    return result


def choose_delta_legs(spot,bias,settings,candidates,available,levels=None):
    if settings.structure_filter and levels is None:raise ValueError('Known support/resistance is required')
    if bias not in ('bullish','bearish'): raise DeltaSelectionError('No directional bias')
    targets={'PE':settings.near_delta if bias=='bullish' else settings.far_delta,
             'CE':settings.far_delta if bias=='bullish' else settings.near_delta}
    if settings.strategy=='credit_spread':
        targets={'PE' if bias=='bullish' else 'CE':settings.near_delta}
    shorts={}
    for kind,target in targets.items():
        valid=[]
        for row in candidates:
            strike=row['strike']; delta=row.get('delta')
            if row['option_type']!=kind or delta is None or not math.isfinite(delta): continue
            if kind=='PE' and not (strike<spot and -1<delta<0): continue
            if kind=='CE' and not (strike>spot and 0<delta<1): continue
            if abs(strike-spot)>settings.delta_scan_distance: continue
            valid.append(row)
        if not valid: raise DeltaSelectionError(f'No valid OTM {kind} delta candidates; download exact delta history')
        if levels is not None:
            in_tolerance=[r for r in valid if abs(abs(r['delta'])-target)<=settings.delta_tolerance+1e-9]
            valid=[r for r in in_tolerance if allowed_strike(r['strike'],kind,levels)]
            if not valid:
                if not in_tolerance:raise DeltaSelectionError(f'No {kind} within delta tolerance; candidate history may be insufficient')
                raise StructureRejected(f'No {kind} within delta tolerance beyond known support/resistance and buffer')
        selected=min(valid,key=lambda r:(abs(abs(r['delta'])-target),abs(r['delta']),r['strike']))
        if abs(abs(selected['delta'])-target)>settings.delta_tolerance+1e-9:
            raise DeltaSelectionError(f'No {kind} within delta target {target:.2f} +/- {settings.delta_tolerance:.2f}; download broader exact delta history or review tolerance')
        shorts[kind]=selected
    hedges=[];sells=[]
    for kind,selected in shorts.items():
        prefix='put' if kind=='PE' else 'call'
        hedges.append(dict(role=prefix+'_hedge',option_type=kind,side=1,
            strike=selected['strike']+(-settings.wing_width if kind=='PE' else settings.wing_width)))
        sells.append(dict(role='short_'+prefix,option_type=kind,side=-1,strike=selected['strike'],selected_delta=selected['delta']))
    legs=hedges+sells
    for leg in legs:
        if (leg['strike'],leg['option_type']) not in available:
            raise DeltaSelectionError(f'Missing exact hedge/contract: {leg["strike"]}{leg["option_type"]}')
        match=next((r for r in candidates if r['strike']==leg['strike'] and r['option_type']==leg['option_type']),None)
        if match:leg['selected_delta']=match['delta']
    return legs,dict(targets=targets,selection_spot=spot,candidates=len(candidates),
                     structure=levels,exposure=spread_exposure(legs,1),
                     selected={k:dict(strike=v['strike'],delta=v['delta']) for k,v in shorts.items()})


def historical_delta_legs(dataset,entry,expiry,bias,settings,available_override=None):
    if dataset.source=='dhan_fixed' and (dataset.metadata.get('selection_mode')!='delta'
        or dataset.metadata.get('delta_sessions',{}).get(str(entry.date()),0)<settings.delta_scan_distance):
        raise DeltaSelectionError('This dataset contains point-selected contracts; download exact delta history first')
    stamp=entry-timedelta(minutes=1)
    spot=next((b.close for b in dataset.spot if b.timestamp==stamp),None)
    if spot is None: raise DeltaSelectionError('Previous-minute Nifty spot is required for historical delta selection')
    candidates=[]
    for bar in dataset.options:
        if bar.timestamp!=stamp or bar.expiry!=expiry: continue
        if not (bar.strike<spot if bar.option_type=='PE' else bar.strike>spot): continue
        try:
            delta,iv=estimate_delta(spot,bar.strike,bar.close,expiry,entry,bar.option_type,settings)
        except ValueError: continue
        candidates.append(dict(strike=bar.strike,option_type=bar.option_type,delta=delta,iv=iv))
    available={(b.strike,b.option_type) for b in dataset.options if b.expiry==expiry and b.timestamp.date()==entry.date()}
    if available_override is not None: available=available_override
    levels=known_structure(dataset.spot,entry,settings.structure_buffer) if settings.structure_filter else None
    legs,audit=choose_delta_legs(spot,bias,settings,candidates,available,levels)
    audit.update(method='estimated_black_scholes',asof=entry.isoformat(),candle_start=stamp.isoformat(),
                 rate_pct=settings.historical_rate_pct,yield_pct=settings.historical_yield_pct)
    return legs,audit


def live_delta_legs(broker,expiry,bias,settings,*,asof=None):
    chain=broker.chain(expiry)
    spot=float(chain.get('last_price',0))
    if not math.isfinite(spot) or spot<=0: raise DeltaSelectionError('Option chain has no valid underlying price')
    candidates=[]; identities={}
    for strike,values in chain.get('oc',{}).items():
        for kind in ('CE','PE'):
            row=values.get(kind.lower()) or {}
            try:
                numeric=float(strike)
                if not numeric.is_integer() or numeric%50: continue
                k=(int(numeric),kind)
                if row.get('security_id') is not None: identities[k]=str(row['security_id'])
                delta=float(row['greeks']['delta'])
                candidates.append(dict(strike=k[0],option_type=kind,delta=delta))
            except (KeyError,TypeError,ValueError): continue
    if settings.structure_filter and asof is None:raise ValueError('Live structure selection needs a decision timestamp')
    levels=known_structure(broker.spot_history(asof.date()),asof,settings.structure_buffer) if settings.structure_filter else None
    legs,audit=choose_delta_legs(spot,bias,settings,candidates,set(identities),levels)
    resolved=broker.resolve(legs,expiry)
    if any(str(l['security_id'])!=identities[(l['strike'],l['option_type'])] for l in resolved):
        raise DeltaSelectionError('Option chain and instrument master contract IDs disagree')
    audit['method']='dhan_live_chain'
    return resolved,audit
