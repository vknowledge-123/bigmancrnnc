"""Closed five-minute MCX Natural Gas signals. No index or order dependencies."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .models import Bar, IST

from .sweep_signals import STEP, pivots, scan, validate_bars

NY = ZoneInfo("America/New_York")


def session_hours(day: date):
    opening = datetime.combine(day, time(9), IST)
    # Regular MCX energy hours follow US daylight saving time.
    summer = opening.astimezone(NY).dst()
    return opening, opening.replace(hour=23, minute=30 if summer else 55)


def analyse(day: date, sessions: dict, asof: datetime):
    opening, closing = session_hours(day)
    end = min(closing, asof.replace(minute=asof.minute // 5 * 5, second=0, microsecond=0))
    rows = [b for b in sessions.get(day, []) if opening <= b.timestamp and b.timestamp + STEP <= end]
    result = dict(date=day, opening=opening, closing=closing, candles=rows,
                  levels=[], events=[], bias=None, previous=None,
                  through=rows[-1].timestamp + STEP if rows else None)
    prior = max((d for d in sessions if d < day and sessions[d]), default=None)
    if prior is None:
        return dict(result, stage="incomplete", reason="Previous session unavailable for this contract")
    start, finish = session_hours(prior)
    previous = [b for b in sessions[prior] if start <= b.timestamp < finish]
    try:
        validate_bars(previous, start, finish)
    except ValueError as exc:
        return dict(result, stage="incomplete", reason=f"Previous session. {exc}")
    first, last = previous[0].open, previous[-1].close
    bias = "long" if last > first else "short" if last < first else "neutral"
    result.update(previous=dict(date=prior, open=first, close=last, window_start=finish-timedelta(hours=5),
                                window_end=finish), bias=bias, levels=pivots(previous, finish),
                  # The chart spans two sessions. Only pivots() narrows the
                  # reference period to the last five hours of the first one.
                  prior_candles=previous)
    if end <= opening:
        return dict(result, stage="before_open", reason="Waiting for the first completed five-minute candle")
    if not rows:
        return dict(result, stage="no_data", reason="No completed bars returned for this date")
    try:
        validate_bars(rows, opening, end)
    except ValueError as exc:
        return dict(result, stage="incomplete", reason=str(exc))
    result.update(scan(rows, result["levels"], bias))
    return result
