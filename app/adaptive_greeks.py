"""Current basket exposure; never add entry Greeks from different timestamps."""
import math
from datetime import date,datetime,time,timedelta
from .models import IST
from .delta_selection import estimate_delta,normal


def estimated_greeks(spot,strike,premium,expiry,asof,kind,s):
    delta,vol=estimate_delta(spot,strike,premium,expiry,asof,kind,s)
    years=(datetime.combine(expiry,time(15,30),IST)-asof).total_seconds()/(365*86400)
    r=s.historical_rate_pct/100;q=s.historical_yield_pct/100
    d1=(math.log(spot/strike)+(r-q+vol*vol/2)*years)/(vol*math.sqrt(years));d2=d1-vol*math.sqrt(years)
    pdf=math.exp(-d1*d1/2)/math.sqrt(2*math.pi);discount=math.exp(-q*years)
    first=-spot*discount*pdf*vol/(2*math.sqrt(years))
    theta=first-r*strike*math.exp(-r*years)*normal(d2)+q*spot*discount*normal(d1) if kind=='CE' else first+r*strike*math.exp(-r*years)*normal(-d2)-q*spot*discount*normal(-d1)
    return dict(delta=delta,gamma=discount*pdf/(spot*vol*math.sqrt(years)),vega=spot*discount*pdf*math.sqrt(years)/100,theta=theta/365,iv_pct=vol*100)


def aggregate(rows,method,asof):
    totals={k:sum(l['quantity']*l['greeks'][k] for l in rows) if all(l['greeks'].get(k) is not None for l in rows) else None for k in ('delta','gamma','vega','theta')}
    return dict(method=method,asof=asof,totals=totals,legs=rows,
        units='Signed quantity-weighted delta/gamma; estimated historical vega per IV percentage point and theta per day. Live values retain broker conventions.')


def historical_exposure(index,spot,stamp,expiry,positions,s):
    asof=stamp+timedelta(minutes=1);rows=[]
    if stamp not in spot:raise ValueError('Nifty minute missing for portfolio Greeks')
    for l in positions:
        b=index.get((stamp,expiry,l['strike'],l['option_type']))
        if b is None:raise ValueError(f'Missing exact contract for portfolio Greeks: {stamp:%H:%M} {l["strike"]}{l["option_type"]}')
        g=estimated_greeks(spot[stamp].close,l['strike'],b.close,expiry,asof,l['option_type'],s)
        rows.append(dict(strike=l['strike'],option_type=l['option_type'],quantity=l['quantity'],greeks=g))
    return aggregate(rows,'estimated_black_scholes',asof.isoformat())


def chain_exposure(chain,positions,received_at):
    rows=[]
    for l in positions:
        match=next((v for k,v in chain.get('oc',{}).items() if float(k)==l['strike']),None)
        option=(match or {}).get(l['option_type'].lower(),{})
        if str(option.get('security_id'))!=str(l['security_id']):raise ValueError('Greeks contract identity mismatch')
        g={}
        for k in ('delta','gamma','vega','theta'):
            try:value=float(option.get('greeks',{})[k]);g[k]=value if math.isfinite(value) else None
            except (KeyError,TypeError,ValueError):g[k]=None
        if g['delta'] is None or not (-1<=g['delta']<=0 if l['option_type']=='PE' else 0<=g['delta']<=1):raise ValueError('Missing or invalid current option delta')
        rows.append(dict(strike=l['strike'],option_type=l['option_type'],quantity=l['quantity'],greeks=g))
    return aggregate(rows,'dhan_live_chain_received',received_at.isoformat())


def hedge_gate(current_delta,added_delta,pnl):
    if pnl is None or not math.isfinite(pnl):return False,'Current group P&L unavailable'
    if pnl>=0:return False,'Hold: position is not losing; no additional exposure'
    if current_delta is None or added_delta is None:return False,'Current portfolio Greeks unavailable'
    if not all(math.isfinite(d) for d in (current_delta,added_delta)):return False,'Invalid portfolio Greeks'
    if abs(current_delta)<1e-9:return False,'Hold: position already delta neutral'
    if current_delta*added_delta>=0:return False,'Rejected: candidate increases directional exposure'
    if abs(current_delta+added_delta)>.9*abs(current_delta):return False,'Rejected: candidate does not reduce absolute delta by at least 10%'
    return True,'One protected adjustment reduces current absolute delta by at least 10%; original stop remains fixed'
