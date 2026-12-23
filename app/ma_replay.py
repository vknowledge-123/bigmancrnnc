"""Comparable, signal-only simulations in underlying price units."""

from datetime import timedelta

from .ma_gap import MODES


def liquidity(session, nifty):
    if nifty:
        marks = session.get("signals", [])
        if not marks:
            return None
        m = marks[0]
        return dict(
            known_at=m["known_at"],
            direction=1 if m["direction"] == "bullish" else -1,
            stop=m.get("stop"),
            setup=m.get("setup_label") or m.get("setup") or "Liquidity",
        )
    entries = session.get("entries", [])
    if not entries:
        return None
    m = entries[0]
    return dict(
        known_at=m["known_at"].isoformat(),
        direction=1 if session["bias"] == "long" else -1,
        stop=m["stop"],
        setup="Swing sweep",
    )


def run_mode(rows, nifty, points, previous, first, s, mode, finished):
    """Process opens, then intrabar exits, then closed-candle signals. No lookahead."""
    step = timedelta(minutes=1 if nifty else 5)
    updates = {p["known_at"]: p for p in points}
    trades = []
    events = []
    live = None
    queued = None
    waiting = None
    latest = previous
    references = {1: None, -1: None}
    stopped = None
    opposite = None
    extreme = None

    def close(trade, reason, price):
        d = trade["direction"]
        fill = price - d * s.slippage
        trade.update(
            reason=reason, exit=fill, exit_time=stamp, net=(fill - trade["entry"]) * d * s.units - s.costs
        )
        events.append(dict(kind=reason, time=stamp, price=price, direction=d))
        return None

    for i, b in enumerate(rows):
        stamp = b.timestamp.isoformat()
        known = (b.timestamp + step).isoformat()
        if queued:
            d = queued["direction"]
            entry = b.open + d * s.slippage
            dist = queued["atr"] * s.stop_mult if queued["atr"] is not None else None
            stop = entry - d * dist if s.exits == "atr" else queued["stop"]
            if stop is None or stop <= 0 or d * (b.open - stop) <= 0 or entry <= 0:
                events.append(dict(kind="Invalid at open", time=stamp, price=b.open, direction=d))
                queued = None
                break
            target = (
                (entry + d * 60 if nifty else None) if s.exits == "existing" else entry + d * s.reward * dist
            )
            live = dict(queued, entry_time=stamp, entry=entry, stop=stop, target=target, trail=[], net=None)
            trades.append(live)
            events.append(dict(kind="Entry " + str(len(trades)), time=stamp, price=entry, direction=d))
            queued = None
            stopped = None
            if len(trades) == 1:
                first = None
        completed = updates.get(known)
        if completed:
            latest = completed
            if completed["close"] > completed["open"]:
                references[1] = completed["low"]
            elif completed["close"] < completed["open"]:
                references[-1] = completed["high"]
        if live:
            d = live["direction"]
            if live.get("exit_next"):
                close(live, "TSL", b.open)
                break
            target = live["target"]
            if not live.get("activated") and (b.low <= live["stop"] if d == 1 else b.high >= live["stop"]):
                price = min(b.open, live["stop"]) if d == 1 else max(b.open, live["stop"])
                live = close(live, "SL", price)
                if len(trades) >= s.limit:
                    break
                stopped = d
                opposite = None
                extreme = b.low if d == 1 else b.high
                continue
            if (
                target is not None
                and not live.get("activated")
                and (b.high >= target if d == 1 else b.low <= target)
            ):
                if s.exits == "atr" and not s.trail:
                    close(live, "TG", target)
                    break
                live["activated"] = known
                events.append(dict(kind="TG → trail", time=stamp, price=target, direction=d))
            if live.get("activated") and references[d] is not None:
                ref = references[d]
                if not live["trail"] or ref != live["trail"][-1]["price"]:
                    live["trail"].append(dict(time=stamp, price=ref))
                if (
                    completed
                    and d * (completed["close"] - completed["open"]) < 0
                    and d * (completed["close"] - ref) < 0
                ):
                    live["exit_next"] = True
            if i == len(rows) - 1 and finished:
                close(live, "Session close", b.close)
            continue

        base = first if first and first["known_at"] == known else None
        choice = mode
        if stopped:
            d = stopped
            extreme = min(extreme, b.low) if d == 1 else max(extreme, b.high)
            if d * (b.close - b.open) < 0:
                opposite = b
            elif (
                opposite
                and d * (b.close - b.open) > 0
                and d * (b.close - (opposite.high if d == 1 else opposite.low)) > 0
            ):
                base = dict(known_at=known, direction=d, stop=extreme, setup="Fresh reversal")
                opposite = None
            if not s.confirm_second:
                choice = "existing"
        cross = completed["cross"] if completed else 0
        signal = None
        if choice == "existing":
            signal = base
        elif choice in ("gap", "either"):
            if choice == "either" and base and cross and base["direction"] != cross:
                events.append(dict(kind="Conflict", time=stamp, price=b.close, direction=0))
                continue
            if choice == "either" and base:
                signal = base
            elif cross and (not stopped or stopped == cross):
                signal = dict(
                    direction=cross,
                    stop=completed["low" if cross == 1 else "high"],
                    known_at=known,
                    setup="MA zero cross",
                )
        else:
            if waiting:
                d = waiting["direction"]
                if b.low <= waiting["stop"] if d == 1 else b.high >= waiting["stop"]:
                    events.append(
                        dict(kind="Setup invalidated", time=stamp, price=waiting["stop"], direction=d)
                    )
                    waiting = None
            if base and waiting is None:
                waiting = dict(base, deadline=i + s.window)
            if waiting:
                d = waiting["direction"]
                if latest and (
                    d * latest["blend"] > 0 if choice == "both" else d * latest["trend"] >= s.moves
                ):
                    signal = waiting
                    waiting = None
                elif i >= waiting["deadline"]:
                    events.append(dict(kind="Confirmation expired", time=stamp, price=b.close, direction=d))
                    waiting = None
        if signal:
            if s.exits != "existing" and not latest:
                continue
            queued = dict(
                direction=signal["direction"],
                stop=signal["stop"],
                setup=signal["setup"],
                original=signal["known_at"],
                known_at=known,
                atr=latest["atr"] if latest else None,
                blend=latest["blend"] if latest else None,
                reading_at=latest["known_at"] if latest else None,
            )
            events.append(
                dict(
                    kind="Confirmed", time=stamp, known_at=known, price=b.close, direction=signal["direction"]
                )
            )
    return dict(
        trades=trades,
        events=events,
        pending=queued if not finished else None,
        waiting=waiting if not finished else None,
    )


def compare(sessions):
    """Use the same complete sessions for every variation."""
    eligible = [s["mix"] for s in sessions if s.get("mix", {}).get("comparable")]
    rows = []
    for mode in MODES:
        pnls = [net for m in eligible for net in m["closed"][mode]]
        gain = sum(max(0, x) for x in pnls)
        loss = sum(max(0, -x) for x in pnls)
        equity = peak = dd = 0
        for x in pnls:
            equity += x
            peak = max(peak, equity)
            dd = max(dd, peak - equity)
        rows.append(
            dict(
                mode=mode,
                trades=len(pnls),
                net=equity if eligible else None,
                win_rate=100 * sum(x > 0 for x in pnls) / len(pnls) if pnls else None,
                profit_factor=gain / loss if loss else None,
                drawdown=dd if eligible else None,
            )
        )
    return dict(included=len(eligible), excluded=len(sessions) - len(eligible), rows=rows)
