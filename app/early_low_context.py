"""Previous-session final-two-hour context; no current-session pivots."""
from datetime import datetime,time,timedelta
from .models import IST
from .price_action import MissingPatternData


def last_two_hours(previous,bars,trend_rule='structure'):
    day=previous.timestamp.date();start=datetime.combine(day,time(13,30),IST)
    index={}
    for bar in bars:
        if start<=bar.timestamp<start+timedelta(hours=2):
            if bar.timestamp in index:raise MissingPatternData('Duplicate previous-session Nifty minute for early long setup')
            index[bar.timestamp]=bar
    rows=[]
    for i in range(120):
        stamp=start+timedelta(minutes=i)
        if stamp not in index:raise MissingPatternData(f'Missing previous-session Nifty minute for early long setup: {stamp:%Y-%m-%d %H:%M}')
        rows.append(index[stamp])
    lows=[];highs=[]
    for i in range(2,len(rows)-2):
        b=rows[i];neighbours=rows[i-2:i]+rows[i+1:i+3]
        pivot=dict(candle=b.timestamp.isoformat(),known_at=(rows[i+2].timestamp+timedelta(minutes=1)).isoformat())
        if all(b.low<x.low for x in neighbours):lows.append(dict(pivot,price=b.low))
        if all(b.high>x.high for x in neighbours):highs.append(dict(pivot,price=b.high))
    net_rise=rows[-1].close>rows[0].open
    higher_lows=len(lows)>=2 and lows[-1]['price']>lows[-2]['price']
    higher_highs=len(highs)>=2 and highs[-1]['price']>highs[-2]['price']
    rising_structure=higher_lows and higher_highs
    if trend_rule not in ('structure','higher_highs'):raise ValueError('Unsupported early-long trend rule')
    uptrend=net_rise and (rising_structure if trend_rule=='structure' else higher_highs)
    return dict(session=str(day),start=start.isoformat(),end=(start+timedelta(hours=2)).isoformat(),
        open=rows[0].open,close=rows[-1].close,net_change=rows[-1].close-rows[0].open,
        trend_rule=trend_rule,net_rise=net_rise,rising_structure=rising_structure,uptrend=uptrend,
        higher_highs=higher_highs,higher_lows=higher_lows,higher_lows_required=trend_rule=='structure',
        swing_definition='Strict 2-left / 2-right one-minute pivots, fully inside 13:30-15:30',
        swing_lows=lows[-2:],swing_highs=highs[-2:])
