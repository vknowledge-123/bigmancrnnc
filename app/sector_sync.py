"""Causal sector selection from synchronized closed one-minute index candles."""
from datetime import datetime,time,timedelta
import math
from .models import IST
from .price_action import MissingPatternData
from .sector_indices import indices_for


def completed(rows,known,label,*,kind='index'):
    opening=datetime.combine(known.date(),time(9,15),IST);index={}
    for b in rows:
        if opening<=b.timestamp and b.timestamp+timedelta(minutes=1)<=known:
            if b.timestamp in index:raise MissingPatternData(f'Duplicate {label} {kind} candle: {b.timestamp.isoformat()}')
            index[b.timestamp]=b
    result=[];stamp=opening
    while stamp+timedelta(minutes=1)<=known:
        if stamp not in index:raise MissingPatternData(f'Missing {label} {kind} candle: {stamp:%Y-%m-%d %H:%M}')
        result.append(index[stamp]);stamp+=timedelta(minutes=1)
    return result


def candle_matches(nifty,rows):
    """Compare aligned, closed minutes. A doji matches only another doji."""
    def colour(bar):
        return (bar.close>bar.open)-(bar.close<bar.open)
    matches=sum(colour(a)==colour(b) for a,b in zip(nifty,rows,strict=True))
    return matches,100*matches/len(nifty)


def returns(rows):
    previous=rows[0].open;values=[]
    for b in rows:values.append((b.close/previous-1)*100);previous=b.close
    return values


def correlation(a,b):
    ma=sum(a)/len(a);mb=sum(b)/len(b)
    aa=[x-ma for x in a];bb=[x-mb for x in b]
    denominator=math.sqrt(sum(x*x for x in aa)*sum(x*x for x in bb))
    if denominator<=1e-15:return None
    return max(-1.,min(1.,sum(x*y for x,y in zip(aa,bb))/denominator))


def select_sector(context,known,bias,s):
    opening=datetime.combine(known.date(),time(9,15),IST)
    count=int((known-opening).total_seconds()//60)
    audit=dict(version=1,membership_version=s.sector_membership_version,known_at=known.isoformat(),start=opening.isoformat(),bias=bias,
        min_match_pct=s.sector_sync_min_match_pct,min_candles=s.sector_sync_min_candles,
        observations=max(0,count),selected_sector=None,sectors=[],
        return_basis='09:15 index open to last completed close',
        matching_basis='Same candle colour (close versus open) at each completed minute; doji matches doji',
        correlation_basis='Informational only; not a qualification rule',
        preference='lowest_return' if bias=='bearish' else 'highest_return')
    if count<s.sector_sync_min_candles:
        return dict(audit,status='insufficient_observations',reason=f'Sector synchronization needs {s.sector_sync_min_candles} completed candles; only {max(0,count)} available')
    nifty=completed(context['nifty'],known,'NIFTY 50')
    # The prior excursion uses a completed close, not an unobservable ordering
    # of intraminute highs/lows. Every sector is sampled at that same minute.
    anchor=(max if bias=='bearish' else min)(range(len(nifty)),key=lambda i:nifty[i].close)
    nifty_excursion=(nifty[anchor].close/nifty[0].open-1)*100
    nreturns=returns(nifty)
    audit.update(nifty_excursion_time=(nifty[anchor].timestamp+timedelta(minutes=1)).isoformat(),
        nifty_excursion_pct=nifty_excursion,nifty_return_pct=(nifty[-1].close/nifty[0].open-1)*100)
    for sector,name in indices_for(s.sector_membership_version):
        rows=completed(context.get('sector_indices',{}).get(sector,[]),known,name)
        corr=correlation(nreturns,returns(rows));gain=(rows[-1].close/rows[0].open-1)*100
        excursion=(rows[anchor].close/rows[0].open-1)*100
        moved=(nifty_excursion>0 and excursion>0) if bias=='bearish' else (nifty_excursion<0 and excursion<0)
        matches,match_pct=candle_matches(nifty,rows)
        synchronized=match_pct+1e-12>=s.sector_sync_min_match_pct and moved
        reason='Synchronized' if synchronized else 'Candle-direction match below threshold' if match_pct+1e-12<s.sector_sync_min_match_pct else 'Did not share Nifty prior upswing' if bias=='bearish' else 'Did not share Nifty prior downswing'
        audit['sectors'].append(dict(sector=sector,index_name=name,open=rows[0].open,close=rows[-1].close,
            return_pct=gain,correlation=corr,matched_candles=matches,match_pct=match_pct,excursion_pct=excursion,synchronized=synchronized,reason=reason,
            instrument=context.get('sector_index_instruments',{}).get(sector)))
    eligible=[r for r in audit['sectors'] if r['synchronized']]
    eligible.sort(key=lambda r:(r['return_pct'] if bias=='bearish' else -r['return_pct'],r['sector']))
    if not eligible:return dict(audit,status='no_synchronized_sector',reason='No sector synchronized with Nifty under the configured rules')
    audit.update(selected_sector=eligible[0]['sector'],status='selected',reason='Selected synchronized sector by '+audit['preference'])
    for priority,row in enumerate(eligible,1):row['priority']=priority
    for row in audit['sectors']:
        row['selected']=row['sector']==audit['selected_sector']
        if row['synchronized']:row['reason']='Selected sector' if row['selected'] else 'Synchronized; lower sector preference'
    return audit
