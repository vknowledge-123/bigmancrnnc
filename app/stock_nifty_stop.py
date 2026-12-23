"""Nifty favourable-move stop: directional point move, not option premium P&L."""
from datetime import timedelta
from . import realtime
from .dhan import quote_fresh,BrokerError


def reference(context,known,s):
    if not s.nifty_cost_sl_enabled or not s.nifty_cost_sl_points:return None
    # Minute-open proxy matches the simulated entry target at :01.
    bar=next((b for b in context.get('nifty',[]) if b.timestamp==known),None)
    if bar is None:raise ValueError('Missing Nifty entry-minute reference for cost SL')
    return bar.open


def historical_trigger(context,stamp,entry,side,s):
    if not s.nifty_cost_sl_enabled or not s.nifty_cost_sl_points or entry is None:return False
    bar=next((b for b in context.get('nifty',[]) if b.timestamp==stamp),None)
    if bar is None:raise ValueError('Missing Nifty position candle for cost SL: '+stamp.isoformat())
    return side*((bar.high if side==1 else bar.low)-entry)>=s.nifty_cost_sl_points


def live_reference(b,now,s):
    if not s.nifty_cost_sl_enabled or not s.nifty_cost_sl_points:return None
    q=realtime.quotes(b,age=s.quote_age_seconds).get('13')
    if not quote_fresh(q,now(),s.quote_age_seconds,depth=False):raise BrokerError('Fresh Nifty reference unavailable for cost SL')
    return q['ltp']


def live_trigger(b,t,now,s):
    if not s.nifty_cost_sl_enabled or not s.nifty_cost_sl_points or t.get('nifty_entry') is None:return False
    try:
        q=realtime.quotes(b,age=s.quote_age_seconds).get('13')
        if not quote_fresh(q,now(),s.quote_age_seconds,depth=False):
            t['nifty_cost_sl_issue']='Waiting for fresh Nifty quote';return False
        t.pop('nifty_cost_sl_issue',None);t['last_nifty_quote']=q
        direction=1 if t.get('bias')=='bullish' else -1 if t.get('bias')=='bearish' else t['side']
        return direction*(q['ltp']-t['nifty_entry'])>=s.nifty_cost_sl_points
    except BrokerError:
        t['nifty_cost_sl_issue']='Nifty quote unavailable; existing exits remain active';return False
