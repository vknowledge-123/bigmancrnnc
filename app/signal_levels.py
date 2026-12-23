"""Read-only Nifty spot levels. All marker timestamps are candle starts."""

from datetime import datetime, timedelta

from .nifty_buy_risk import MINUTE, check_reversal
from .stock_reentry import confirmation


def _record(marker, kind, bar, price, **details):
    marker["events"].append(
        dict(
            event=kind,
            time=bar.timestamp.isoformat(),
            known_at=(bar.timestamp + MINUTE).isoformat(),
            price=price,
            **details,
        )
    )


def _track(mark, bars, start, number):
    """Freeze risk at confirmation. A target hands control to the 3m trail."""
    stamp = datetime.fromisoformat(mark["time"])
    long = mark["direction"] == "bullish"
    direction = 1 if long else -1
    day_stop = (mark.get("setup") or "").startswith(("gap_", "early_"))
    if day_stop:
        start = stamp.replace(hour=9, minute=15)
    start = min(start, stamp)
    scan = [b for t, b in bars.items() if start <= t <= stamp]
    swing = min(reversed(scan), key=lambda b: b.low) if long else max(reversed(scan), key=lambda b: b.high)
    stop = swing.low if long else swing.high
    target = round(mark["price"] + 60 * direction, 2)
    mark.update(
        number=number,
        stop=stop,
        stop_time=swing.timestamp.isoformat(),
        stop_basis="day" if day_stop else "swing",
        target=target,
        events=[],
        trail=[],
        phase="open",
        through=next(reversed(bars)).isoformat(),
    )
    trail = {}
    for t, b in bars.items():
        if t <= stamp:
            continue
        at = t + MINUTE
        if not trail:
            # A one-minute candle cannot reveal which extreme came first.
            if b.low <= stop if long else b.high >= stop:
                _record(mark, "SL", b, stop)
                mark["phase"] = "stopped"
                return at
            if not (b.high >= target if long else b.low <= target):
                continue
            _record(mark, "TG", b, target)
            mark["phase"] = "trailing"
            trail = dict(trail_active=True, trail_activated_at=at.isoformat(), exit_direction=direction)
        previous = trail.get("trail_reference")
        hit = check_reversal(trail, bars, at)
        reference = trail.get("trail_reference")
        if reference and reference != previous:
            mark["trail"].append(
                dict(
                    time=t.isoformat(),
                    known_at=at.isoformat(),
                    price=trail["trail_level"],
                    reference=reference["timestamp"],
                )
            )
        if hit:
            _record(mark, "TSL", b, trail["trail_level"], close=b.close)
            mark["phase"] = "trailed_out"
            return None
    return None


def with_levels(markers, candles, marker_for):
    """Only an initial spot stop can release one fresh same-direction signal."""
    if not markers or not candles:
        return []
    first = markers[0]
    stamp = datetime.fromisoformat(first["time"])
    origin = stamp.replace(hour=9, minute=15)
    close = origin.replace(hour=15, minute=30)
    cursor = origin
    while cursor in candles and cursor < close:
        cursor += MINUTE
    # Never resolve a stop, a reversal or a three-minute bar across missing data.
    if cursor <= stamp:
        first["phase"] = "incomplete"
        return [first]
    bars = {t: b for t, b in candles.items() if origin <= t < cursor}
    start = datetime.fromisoformat(first.get("swing_start") or first["time"])
    stopped = _track(first, bars, start, 1)
    result = [first]
    if stopped and stopped < cursor:
        known, audit = confirmation(
            bars.values(),
            stamp.date(),
            first["direction"],
            stopped,
            close + timedelta(seconds=1),
            None,
            cursor,
        )
        if known:
            audit.update(
                stage="confirmed",
                bias=first["direction"],
                entry_setup="nifty_stop_reentry",
                signal_time=known.isoformat(),
            )
            retry = marker_for(audit)
            _track(retry, bars, stopped - MINUTE, 2)
            result.append(retry)
    return result
