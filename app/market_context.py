"""Observable reference levels, not inferred order-book liquidity.

Pivots require two completed right-hand candles. Break/reclaim tests use levels
known before the tested candle; two-close confirmation uses earlier levels.
"""
from datetime import datetime,time,timedelta
from math import floor
from .models import IST
from .strategy import previous_candle
from .price_action import MissingPatternData


def closed_minutes(spot,day,asof):
    end=asof.replace(second=0,microsecond=0);start=datetime.combine(day,time(9,15),IST)
    end=min(end,datetime.combine(day,time(15,30),IST))
    rows=sorted([b for b in spot if start<=b.timestamp and b.timestamp+timedelta(minutes=1)<=end],key=lambda b:b.timestamp)
    expected=max(0,int((end-start).total_seconds()/60))
    if len(rows)!=expected or any(b.timestamp!=start+timedelta(minutes=i) for i,b in enumerate(rows)):
        raise MissingPatternData('Minute context requires uninterrupted Nifty candles from 09:15 to the last completed minute')
    return rows


def reference_levels(rows,previous):
    levels=[dict(name='previous_day_high',price=previous.high),dict(name='previous_day_low',price=previous.low)]
    if not rows:return levels,{}
    levels.extend([dict(name='day_high',price=max(b.high for b in rows)),dict(name='day_low',price=min(b.low for b in rows))])
    if len(rows)>=3:
        levels.extend([dict(name='opening_high',price=max(b.high for b in rows[:3])),dict(name='opening_low',price=min(b.low for b in rows[:3]))])
    pivots={}
    for i in range(2,len(rows)-2):
        b=rows[i];others=rows[i-2:i]+rows[i+1:i+3]
        if all(b.high>x.high for x in others):pivots['swing_high']=dict(name='swing_high',price=b.high,candle=b.timestamp.isoformat(),known_at=(rows[i+2].timestamp+timedelta(minutes=1)).isoformat())
        if all(b.low<x.low for x in others):pivots['swing_low']=dict(name='swing_low',price=b.low,candle=b.timestamp.isoformat(),known_at=(rows[i+2].timestamp+timedelta(minutes=1)).isoformat())
    levels.extend(pivots.values())
    rounded=floor(rows[-1].close/100)*100
    levels.extend(dict(name='round_'+str(p),price=p) for p in range(rounded-200,rounded+301,100) if p>0)
    # The impulse begins at the latest causally confirmed swing; fib is only a
    # reference. It is never an independent entry or adjustment trigger.
    fib={}
    for direction,anchor in [('bullish','swing_low'),('bearish','swing_high')]:
        if anchor not in pivots:continue
        p=pivots[anchor];sub=[b for b in rows if b.timestamp.isoformat()>=p['candle']]
        low=p['price'] if direction=='bullish' else min(b.low for b in sub)
        high=max(b.high for b in sub) if direction=='bullish' else p['price']
        if high<=low:continue
        fib[direction]=dict(low=low,high=high,anchor_known_at=p['known_at'],levels={str(r):high-r*(high-low) if direction=='bullish' else low+r*(high-low) for r in (.382,.5,.618)})
    return levels,fib


def context_from_rows(rows,previous,start='10:15'):
    if not rows:raise MissingPatternData('No completed Nifty minute yet')
    last=rows[-1];known=last.timestamp+timedelta(minutes=1)
    levels,fib=reference_levels(rows[:-1],previous)
    prior_close=rows[-2].close if len(rows)>1 else last.open
    events=[]
    for level in levels:
        price=level['price'];tags=[]
        if last.low<price<last.close:tags.append('sweep_below_reclaim')
        if last.high>price>last.close:tags.append('sweep_above_reject')
        if prior_close<=price<last.close:tags.append('close_break_above')
        if prior_close>=price>last.close:tags.append('close_break_below')
        for tag in tags:events.append(dict(level=level['name'],price=price,event=tag))
    opening=rows[0].open
    gap='above_previous_high' if opening>previous.high else 'below_previous_low' if opening<previous.low else 'inside_previous_range'
    bodies=dict(colour='green' if last.close>last.open else 'red' if last.close<last.open else 'doji',
        green_breaks_previous_red=len(rows)>1 and rows[-2].close<rows[-2].open and last.close>last.open and last.close>rows[-2].high,
        red_breaks_previous_green=len(rows)>1 and rows[-2].close>rows[-2].open and last.close<last.open and last.close<rows[-2].low)
    management=None;boundary=datetime.combine(known.date(),time.fromisoformat(start),IST)
    if last.timestamp>=boundary and len(rows)>=2:
        # Full-day close breakout takes priority. A wick reclaim does not count.
        high=max(b.high for b in rows[:-1]);low=min(b.low for b in rows[:-1])
        if last.close>high:management=dict(bias='bullish',reason='closed_above_running_day_high',level=high)
        elif last.close<low:management=dict(bias='bearish',reason='closed_below_running_day_low',level=low)
        # Alternative: two successive closes beyond a daily/swing level that
        # was already known before BOTH candles. No hindsight pivot use.
        if management is None and len(rows)>=4 and rows[-2].timestamp>=boundary:
            old_levels,_=reference_levels(rows[:-2],previous)
            for level in old_levels:
                p=level['price'];name=level['name']
                if name in ('previous_day_high','swing_high') and rows[-3].close<=p<rows[-2].close and last.close>p and last.close>last.open:
                    management=dict(bias='bullish',reason='two_closes_above_'+name,level=p);break
                if name in ('previous_day_low','swing_low') and rows[-3].close>=p>rows[-2].close and last.close<p and last.close<last.open:
                    management=dict(bias='bearish',reason='two_closes_below_'+name,level=p);break
    if management:management.update(time=known.isoformat(),candle=last.timestamp.isoformat(),close=last.close)
    gap_status=('gap_retained' if last.close>previous.high else 'gap_retracing_or_failed') if gap=='above_previous_high' else ('gap_retained' if last.close<previous.low else 'gap_retracing_or_failed') if gap=='below_previous_low' else 'no_directional_gap'
    return dict(version=1,asof=known.isoformat(),candle=last.timestamp.isoformat(),spot=last.close,
        session_open=opening,gap=gap,gap_status=gap_status,levels=levels,fibonacci=fib,candle_pattern=bodies,
        level_events=events,management_event=management,note='Observed levels are liquidity references, not known stop orders. Fibonacci and round numbers are context only; entry rules remain unchanged.')


def market_context(spot,daily,day,asof,start='10:15'):
    return context_from_rows(closed_minutes(spot,day,asof),previous_candle(daily,day),start)


def context_timeline(spot,daily,day,asof,start='10:15'):
    rows=closed_minutes(spot,day,asof);previous=previous_candle(daily,day)
    return [context_from_rows(rows[:i],previous,start) for i in range(1,len(rows)+1)]


def adaptive_events(spot,daily,day,asof,start='10:15'):
    return [c['management_event'] for c in context_timeline(spot,daily,day,asof,start) if c['management_event']]
