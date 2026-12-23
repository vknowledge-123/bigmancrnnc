"""Shared closed five-minute swing and reversal rules."""
from datetime import datetime, timedelta

from .models import Bar

STEP = timedelta(minutes=5)


def pivots(previous: list[Bar], close: datetime, hours: int = 5, strength: int = 2):
    """Only confirm strict pivots with all neighbours inside the reference window."""
    window = [b for b in previous if close - timedelta(hours=hours) <= b.timestamp < close]
    result = []
    for i in range(strength, len(window) - strength):
        center = window[i]
        others = window[i-strength:i] + window[i+1:i+1+strength]
        for kind, extreme in (("low", min), ("high", max)):
            price = getattr(center, kind)
            boundary = extreme(getattr(b, kind) for b in others)
            if (price < boundary if kind == "low" else price > boundary):
                result.append(dict(kind=kind, price=price, time=center.timestamp,
                                   known_at=window[i+strength].timestamp + STEP))
    return result


def scan(rows: list[Bar], levels: list[dict], bias: str):
    """Follow one setup to the first confirmed signal. Marker prices are references."""
    events = []
    state = dict(stage="waiting_sweep", events=events)
    if bias == "neutral":
        return dict(state, stage="doji")
    long = bias == "long"
    kind = "low" if long else "high"
    levels = [p for p in levels if p["kind"] == kind]
    if not levels:
        return dict(state, stage="no_swings")
    opposite = None
    extreme = None
    for bar in rows:
        at = bar.timestamp + STEP
        price = getattr(bar, kind)
        if (bar.close < bar.open if long else bar.close > bar.open):
            opposite = bar
        if state["stage"] == "waiting_sweep":
            swept = [p for p in levels if (price < p["price"] if long else price > p["price"])]
            if not swept:
                continue
            level = (min if long else max)(p["price"] for p in swept)
            events.append(dict(event="sweep", time=bar.timestamp, known_at=at,
                               price=level, extreme=price, swept=swept))
            state.update(stage="waiting_virtual", sweep_level=level)
        if state["stage"] == "waiting_stop":
            if (price <= extreme if long else price >= extreme):
                events.append(dict(event="virtual_stop", time=bar.timestamp, known_at=at,
                                   price=extreme))
                state["stage"] = "waiting_real"
            # A stop candle cannot double as the next confirmation.
            continue
        virtual = state["stage"] == "waiting_virtual"
        if virtual:
            extreme = price if extreme is None else (min if long else max)(extreme, price)
        if opposite is None:
            continue
        threshold = opposite.high if long else opposite.low
        reversal = (bar.close > bar.open and bar.close > threshold if long else
                    bar.close < bar.open and bar.close < threshold)
        if not reversal:
            continue
        events.append(dict(event="virtual" if virtual else "signal",
                           time=bar.timestamp, known_at=at, price=bar.close,
                           opposite_time=opposite.timestamp, threshold=threshold))
        if virtual:
            state.update(stage="waiting_stop", virtual_stop=extreme, virtual_at=at)
            # Consume the first reversal. Require an opposite candle for the next one.
            opposite = None
        else:
            state.update(stage="confirmed", signal_at=at, signal_price=bar.close)
            break
    return state


def validate_bars(rows, start, end):
    cursor = start
    for bar in rows:
        if cursor >= end:
            raise ValueError(f"Unexpected candle after the last regular bar at {bar.timestamp:%Y-%m-%d %H:%M} IST")
        if bar.timestamp != cursor:
            raise ValueError(f"Missing or misaligned 5-minute candle at {cursor:%Y-%m-%d %H:%M} IST")
        cursor += STEP
    if cursor != end:
        raise ValueError(f"Missing 5-minute candle at {cursor:%Y-%m-%d %H:%M} IST")
