"""Causal, same-stock second-entry policy shared by replay and execution."""
from datetime import datetime,timedelta
from .price_action import MissingPatternData

STOP_REASONS={'stop','stop_gap','cost_sl','cost_sl_gap'}


def window(trades,s,now=None):
    if len(trades)>=s.trade_limit():return None,'Daily trade limit reached'
    if len(trades)!=1:return None,'Re-entry requires exactly one completed trade'
    first=trades[0]
    if first.get('reason') not in STOP_REASONS:
        return None,'No re-entry: first trade did not exit through SL'
    deadline=datetime.fromisoformat(first['entry_time'])+timedelta(minutes=60)
    exited=datetime.fromisoformat(first['exit_time'])
    if exited>deadline:return None,'No re-entry: first SL occurred after 60 minutes'
    if now is not None and now>deadline:return None,'Same-stock re-entry window expired (60 minutes from first entry)'
    return deadline,None


def confirmation(bars,day,bias,after,deadline,s,asof=None):
    # Both the opposite candle and breakout candle must start after flattening.
    # A partially observed exit candle cannot become the new reference.
    stamp=after.replace(second=0,microsecond=0)
    if stamp<after:stamp+=timedelta(minutes=1)
    end=min(deadline-timedelta(seconds=1),asof or deadline)
    index={b.timestamp:b for b in bars if b.timestamp.date()==day}
    opposite=None;bull=bias=='bullish'
    while stamp+timedelta(minutes=1)<=end:
        bar=index.get(stamp)
        if bar is None:raise MissingPatternData(f'Missing re-entry stock candle: {stamp:%Y-%m-%d %H:%M}')
        known=stamp+timedelta(minutes=1)
        forward=bar.close>bar.open if bull else bar.close<bar.open
        backward=bar.close<bar.open if bull else bar.close>bar.open
        if forward and opposite is not None and (bar.close>opposite.high if bull else bar.close<opposite.low):
            return known,dict(rule='same_stock_stop_reentry',candle=bar.model_dump(mode='json'),
                opposite=opposite.model_dump(mode='json'),level=opposite.high if bull else opposite.low,
                known_at=known.isoformat(),entry_not_before=(known+timedelta(seconds=1)).isoformat(),
                reentry_deadline=deadline.isoformat())
        if backward:opposite=bar
        stamp+=timedelta(minutes=1)
    return None,None


def bracket_exit_reason(trade):
    """Only a reconciled exit fill linked to a bracket leg authorizes retry."""
    if trade.get('exit_reason'):return trade['exit_reason']
    filled={f['order_id'] for f in trade.get('fills',{}).values() if f['side']==-trade['side']}
    legs={l.get('legName') for l in trade.get('bracket',[]) if str(l.get('orderId')) in filled}
    if legs=={'STOP_LOSS_LEG'}:return 'cost_sl' if trade.get('cost_sl_active') else 'stop'
    if legs=={'TARGET_LEG'}:return 'target'
    return 'broker_bracket_exit'
