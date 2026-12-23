"""Closed-candle structure and auditable basket exposure. No future bars."""
from datetime import datetime, time, timedelta
from .models import IST
from .price_action import MissingPatternData


class StructureRejected(ValueError):
    """A valid price-action constraint excludes this entry, not a data gap."""


def known_structure(bars, asof, buffer=0):
    end=asof.replace(second=0,microsecond=0)
    start=datetime.combine(end.date(),time(9,15),IST)
    closed=[b for b in bars if start<=b.timestamp and b.timestamp+timedelta(minutes=1)<=end]
    expected=int((end-start).total_seconds()/60)
    stamps={b.timestamp for b in closed}
    if expected<1 or len(closed)!=expected or len(stamps)!=expected or any(start+timedelta(minutes=i) not in stamps for i in range(expected)):
        raise MissingPatternData('Support/resistance needs every completed Nifty minute from 09:15 to entry')
    return dict(method='completed_session_extremes',support=min(b.low for b in closed),
                resistance=max(b.high for b in closed),buffer=buffer,asof=end.isoformat(),candles=len(closed))


def allowed_strike(strike,kind,levels):
    return strike<levels['support']-levels['buffer'] if kind=='PE' else strike>levels['resistance']+levels['buffer']


def spread_exposure(legs,quantity):
    """A net delta is reported only when every option delta is available."""
    deltas=[l.get('entry_delta',l.get('selected_delta')) for l in legs]
    if any(d is None for d in deltas):return dict(net_delta=None,delta_units=None)
    net=sum(l['side']*d for l,d in zip(legs,deltas))
    return dict(net_delta=net,delta_units=net*quantity,
                note='Signed basket delta at this basket entry; adjustment baskets have different timestamps.')
