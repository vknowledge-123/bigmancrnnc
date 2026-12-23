"""Closed-minute adaptive Nifty spread replay and matched A-E comparisons."""

from collections import defaultdict
from datetime import datetime, time, timedelta

from . import selling_policy as policy
from .models import IST, BacktestRequest
from .strategy import fill_price, trading_cost
from .price_action import shortcut_rejection
from .opening_stock_signals import gap_rejection
from .nifty_bias import breakouts, direction_at
from .backtest import run_backtest

LABELS = {
    "A": "Saved legacy settings",
    "B": "Unified Nifty + fixed spread",
    "C": "Unified + dynamic Greeks",
    "D": "Greeks + OI",
    "E": "Greeks + OI + automatic management",
}


def retry_invalid(audit, spot, signal, stamp, s):
    """Never carry a rejected signal through a failed breakout or a new opposite move."""
    price = spot[stamp].open
    reason = shortcut_rejection(dict(audit), price) or gap_rejection(
        dict(audit), stamp, rows=spot, price=price
    )
    if reason:
        return reason
    if stamp == signal:
        return None
    if audit.get("confirmation_deadline") and stamp > datetime.fromisoformat(audit["confirmation_deadline"]):
        return "Opening setup expired"
    bias = audit["bias"]
    latest = spot[stamp - policy.MINUTE]
    previous = [bar for t, bar in spot.items() if t < signal]
    if bias == "bullish" and min(latest.low, price) < min(b.low for b in previous):
        return "Nifty broke the signal session low"
    if bias == "bearish" and max(latest.high, price) > max(b.high for b in previous):
        return "Nifty broke the signal session high"
    level = audit.get("confirmation_level") or spot[signal - policy.MINUTE].open
    if min(latest.close, price) <= level if bias == "bullish" else max(latest.close, price) >= level:
        return "Nifty lost the confirmation level"
    if stamp.time() > time.fromisoformat(s.adjustment_time):
        events = breakouts(spot.values(), stamp.date(), stamp, s.adjustment_time)
        if direction_at(events, stamp, bias) != bias:
            return "Opposite Nifty breakout"
    return None


def session(data, day, s, version, futures, prior, cancel, option_loader=None):
    trial = version == "F"
    if trial:
        s = trial_settings(s)
    cutoff = datetime.combine(day, time.fromisoformat(s.exit_time), IST)
    res = dict(date=str(day), status="skipped", pnl=None, adjustments=[], management_log=[], variant=version)

    def skip(reason):
        return dict(res, reason=reason)

    if not s.auto_max_trades:
        return skip("Trades disabled")
    spot = {b.timestamp: b for b in data.spot if b.timestamp.date() == day}
    cursor = None
    while True:
        known, audit = policy.signal(data.spot, data.daily, day, s, cutoff, futures, prior, resume=cursor)
        res.update(entry_confirmation=audit, bias=audit.get("bias"), daily_bias=audit.get("daily_bias"))
        if not known or known >= cutoff:
            return skip(audit.get("reason") or "No eligible Nifty confirmation")
        if known not in spot:
            raise ValueError("Missing Nifty entry minute")
        if not shortcut_rejection(audit, spot[known].open):
            break
        if cursor and known <= cursor:
            raise ValueError("Signal cursor did not advance")
        cursor = known
    options = [b for b in data.options if b.timestamp.date() == day and b.expiry >= day]
    if options:
        res["expiry"] = str(min(b.expiry for b in options))
    if option_loader:
        try:
            options, history = option_loader(data, day, options, known)
            if history:
                res["oi_history"] = history
        except (ValueError, RuntimeError) as exc:
            if cancel():
                raise
            return dict(res, status="incomplete", reason=str(exc))
    if not options:
        raise ValueError("No option history")
    expiry = min(b.expiry for b in options)
    res["expiry"] = str(expiry)
    timeline = defaultdict(dict)
    for b in options:
        if b.expiry != expiry:
            continue
        k = b.strike, b.option_type
        if k in timeline[b.timestamp]:
            raise ValueError("Duplicate option minute")
        timeline[b.timestamp][k] = b
    signal = known
    if trial:
        res["entry_attempts"] = []
        if audit.get("mode") != "price_action" or audit.get("stage") != "confirmed":
            return skip("Confirmed Nifty price action required")
    cash = fees = 0.0
    books = []
    fills = []
    path = []

    def prices(plan, stamp, enter=False, field="open"):
        values = {}
        for l in plan["legs"]:
            k = policy.identity(l)
            bar = timeline.get(stamp, {}).get(k)
            if not bar or bar.lot_size != plan["lot_size"]:
                raise ValueError(f"Missing or mismatched {expiry} {k[0]}{k[1]} {stamp:%H:%M}")
            values[l["role"]] = fill_price(getattr(bar, field), (l["side"] > 0) == enter, s)
        return values

    def open_book(plan, stamp, action):
        nonlocal cash, fees
        qty = plan["quantity"]
        values = prices(plan, stamp, True)
        risk = policy.limits(plan, qty, values, s)
        if not s.min_credit <= risk["credit"] < plan["width"]:
            return "Fill credit outside limits"
        if risk["risk"] + sum(b["risk"]["risk"] for b in books if b["qty"]) > policy.budget(s) + min(0, cash):
            return "Opening prices exceed remaining risk budget"
        if (
            max(risk["capital"], values[plan["legs"][0]["role"]] * qty + risk["fees"])
            + sum(b["risk"]["capital"] for b in books if b["qty"])
            > s.capital_limit
        ):
            return "Capital limit"
        for leg in plan["legs"]:
            role = leg["role"]
            ref = plan["short" if leg["side"] < 0 else "hedge"]["price"]
            limit = plan.get("entry_limits", {}).get(role, s.auto_max_slippage)
            adverse = (values[role] - ref) * leg["side"]
            if adverse > limit + 1e-8:
                if trial and action == "original":
                    return f"{role} adverse move {adverse:.2f} exceeds {limit:.2f}"
                return "Entry price moved beyond slippage cap"
        cash += risk["initial_credit"] - risk["fees"]
        fees += risk["fees"]
        books.append(dict(plan=plan, entry=values, qty=qty, risk=risk, action=action, stamp=stamp))

    def mark(stamp, close=False, remaining=0):
        nonlocal cash, fees
        net = cash
        costs = fees
        for book in books:
            qty = book["qty"] - remaining
            if qty <= 0:
                continue
            values = prices(book["plan"], stamp, field="open" if close else "close")
            for leg in book["plan"]["legs"]:
                role = leg["role"]
                value = values[role]
                cost = trading_cost(value, qty, s)
                net += value * leg["side"] * qty - cost
                costs += cost
                if close:
                    entry = book["entry"][role]
                    quote = book["plan"]["short" if leg["side"] < 0 else "hedge"]
                    fills.append(
                        dict(
                            leg,
                            basket=book["action"],
                            quantity=qty,
                            entry=entry,
                            exit=value,
                            entry_delta=quote["greeks"]["delta"],
                            entry_iv_pct=quote["greeks"]["iv_pct"],
                            entry_time=(book["stamp"] + timedelta(seconds=1)).isoformat(),
                            exit_time=stamp.isoformat(),
                            gross_pnl=round((value - entry) * leg["side"] * qty, 2),
                        )
                    )
            if close:
                book["qty"] = remaining
        if close:
            cash, fees = net, costs
        return round(net, 2), round(costs, 2)

    for delay in range(4 if trial else 1):
        known = signal + delay * policy.MINUTE
        if cancel():
            raise ValueError("Cancelled")
        if known >= cutoff:
            return skip("Entry window reached square-off")
        if known not in spot:
            raise ValueError(f"Missing Nifty entry minute {known:%H:%M}")
        ctx = policy.market(data.spot, known)
        if trial:
            attempt = dict(at=known.isoformat(), spot=ctx["spot"], delay=delay)
            res["entry_attempts"].append(attempt)
            reason = retry_invalid(audit, spot, signal, known, s)
            if reason:
                attempt.update(reason=reason)
                return skip(reason)
            ctx["opening_minute"] = known.time() == time(9, 16)
            early = known.time() < time(9, 36)
            if early:
                ctx["trend"] = res["bias"]
            ctx["trend_source"] = "Confirmed Nifty price action" if early else "9/21 EMA"
            attempt.update(trend_source=ctx["trend_source"])
        chain = policy.history_quotes(timeline, ctx, known, s, expiry)

        def incomplete(reason):
            if trial:
                attempt.update(reason=reason)
            return dict(res, status="incomplete", reason=reason)

        if not chain:
            return incomplete("Missing pre-entry option minute")
        use_oi = version in ("D", "E", "F")
        if use_oi and not any(q["oi"] is not None for q in chain.values()):
            return incomplete(
                f"Missing historical OI for {expiry}. Import exact-contract OI or choose the nearest expiry."
            )
        if use_oi and known.time() > time(9, 16) and not any(q["change"] is not None for q in chain.values()):
            return incomplete(
                f"No consecutive same-contract OI observations for {expiry} at {known:%H:%M} IST"
            )
        options, search = policy.choose(
            chain, ctx, res["bias"], s, oi=use_oi, baseline=version == "B", flexible=trial
        )
        res.update(selection=search)
        if not options:
            rejected = search["rejected"]
            if search.get("requested_strikes") and (
                rejected.get("missing requested short")
                or rejected.get("missing short OI")
                or rejected.get("missing consecutive OI")
                and known.time() > time(9, 16)
            ):
                return incomplete(
                    f"Missing requested short or matching OI for {expiry} at {known:%H:%M} IST. Requested strikes {search['requested_strikes']}."
                )
            if (
                res.get("oi_history", {}).get("mode") == "selected"
                and known.time() > time(9, 16)
                and rejected.get("missing consecutive OI")
            ):
                return incomplete(
                    f"Limited OI coverage for {expiry} at {known:%H:%M} IST. Import exact-contract OI or run the nearest expiry separately."
                )
            issue = "No eligible spread. " + str(rejected)
        else:
            main = options[0]
            search["chosen"] = main
            if trial:
                attempt.update(
                    strike=main["strike"],
                    limits=main["entry_limits"],
                    evidence=main["evidence"],
                    oi_change=main["short"]["change"],
                    hedge=main["legs"][0]["strike"],
                )
            issue = open_book(main, known, "original")
        if trial:
            attempt.update(reason=issue or "Entered")
        if not issue:
            break
    else:
        return skip(issue)
    locked = books[0]["risk"]
    res.update(
        locked=locked,
        entry_time=(known + timedelta(seconds=1)).isoformat(),
        entry_price_bar_time=known.isoformat(),
        entry_fill_model="minute_open_proxy",
        strategy="bull_put_spread" if res["bias"] == "bullish" else "bear_call_spread",
        quantity=main["quantity"],
        spot=ctx["spot"],
        lot_size=main["lot_size"],
        credit_cash=locked["initial_credit"],
        entry_greeks=dict(
            method="estimated_black_scholes",
            totals=main["greeks"],
            candle_start=(known - policy.MINUTE).isoformat(),
            asof=known.isoformat(),
            rate_pct=s.historical_rate_pct,
            yield_pct=s.historical_yield_pct,
        ),
    )
    stamp = known
    used = False

    def observe(t, pnl, total, kind):
        path.append(
            dict(
                time=t.isoformat(),
                pnl=pnl,
                fees=total,
                gross_pnl=round(pnl + total, 2),
                kind=kind,
                bar_time=(stamp - policy.MINUTE if kind == "minute_close" else stamp).isoformat(),
            )
        )

    while True:
        if cancel():
            raise ValueError("Replay cancelled")
        pnl, total = mark(stamp)
        stamp += policy.MINUTE
        observe(stamp, pnl, total, "minute_close")
        reason = "square_off" if stamp >= cutoff else policy.exit_check(pnl, locked, s)
        decision = dict(action="exit" if reason else "hold", reason=reason or "Automatic management disabled")
        if version in ("E", "F") and not reason:
            ctx = policy.market(data.spot, stamp)
            active = [b for b in books if b["qty"]]
            tracked = {policy.identity(l) for b in active for l in b["plan"]["legs"]}
            chain = policy.history_quotes(timeline, ctx, stamp, s, expiry, tracked)
            decision = policy.manage(main, active[0]["qty"], locked, pnl, chain, ctx, s, used)
            if "hedge_search" in decision:
                chain = policy.history_quotes(timeline, ctx, stamp, s, expiry)
                decision = policy.manage(main, active[0]["qty"], locked, pnl, chain, ctx, s, used)
            if used and all(chain[k]["greeks"] for k in tracked):
                decision["greeks"] = {
                    k: sum(policy.exposure(b["plan"]["legs"], chain, b["qty"])[k] for b in active)
                    for k in policy.GREEKS
                }
                decision["stress"] = policy.stress(decision["greeks"])
            if decision["action"] == "exit":
                reason = decision["reason"]
        decision.update(asof=stamp.isoformat(), net=pnl)
        res["management_log"].append(decision)
        action = decision["action"]
        if action in ("roll", "reduce", "hedge"):
            if action == "reduce":
                mark(stamp, True, decision["remaining"])
                used = True
            else:
                if action == "roll":
                    mark(stamp, True)
                    reason = policy.exit_check(cash, locked, s)
                issue = reason or open_book(decision["plan"], stamp, action)
                if issue:
                    decision.update(rejection=issue)
                    if action == "roll":
                        reason = "Roll cancelled after close. " + issue
                else:
                    used = True
            res["adjustments"].append(
                dict(
                    status="entered" if used else "skipped",
                    event=decision,
                    entry_time=(stamp + timedelta(seconds=1)).isoformat(),
                    reason=decision.get("rejection", decision["reason"]),
                )
            )
        if reason:
            pnl, total = mark(stamp, True)
            observe(stamp, pnl, total, "exit_open")
            return dict(
                res,
                status="closed",
                reason=reason,
                pnl=pnl,
                fees=total,
                exit_time=stamp.isoformat(),
                legs=fills,
                intraday_curve=path,
            )


def summary(days):
    net = peak = drawdown = 0.0
    curve = []
    trades = []
    for day in days:
        if day["status"] != "closed":
            continue
        trades.append(day)
        for point in day["intraday_curve"]:
            equity = net + point["pnl"]
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
            curve.append(dict(time=point["time"], equity=round(equity, 2)))
        net += day["pnl"]
    wins = [d["pnl"] for d in trades if d["pnl"] > 0]
    losses = [d["pnl"] for d in trades if d["pnl"] < 0]
    return dict(
        sessions=len(days),
        trades=len(trades),
        net_pnl=round(net, 2) if days else None,
        max_drawdown=round(drawdown, 2) if days else None,
        win_rate=round(100 * len(wins) / len(trades), 2) if trades else None,
        profit_factor=round(sum(wins) / -sum(losses), 3) if losses else None,
        average_loss=round(sum(losses) / len(losses), 2) if losses else None,
        fees=round(sum(d["fees"] for d in trades), 2),
        worst_day=min((d["pnl"] for d in trades), default=None),
        skipped=sum(d["status"] == "skipped" for d in days),
        incomplete=sum(d["status"] == "incomplete" for d in days),
    ), curve


def replay_day(data, day, s, version, futures, prior, cancel, option_loader=None):
    try:
        if version == "A":
            original = s.model_copy(update={"management_mode": "legacy"})
            request = BacktestRequest(dataset_id="baseline", start_date=day, end_date=day, settings=original)
            row = run_backtest(data, request, cancelled=cancel)["days"][0]
            return dict(row, variant="A")
        return session(data, day, s, version, futures, prior, cancel, option_loader)
    except (ValueError, RuntimeError, KeyError) as exc:
        if cancel():
            raise ValueError("Cancelled") from exc
        return dict(date=str(day), variant=version, status="incomplete", pnl=None, reason=str(exc))


def trial_settings(s):
    return s.model_copy(update={"auto_risk": min(s.auto_risk, 3000.0)})


def trial_comparison(rows):
    matched = [r for r in rows if all(r[k]["status"] != "incomplete" for k in ("E", "F"))]
    return dict(
        excluded=[r["E"]["date"] for r in rows if r not in matched],
        metrics={k: summary([r[k] for r in matched])[0] for k in ("E", "F")},
        slippage_pct=1,
        floor=0.5,
        ceiling=3,
        retries=3,
    )


def report(name, s, rows, split=None):
    trial = bool(rows and "F" in rows[0])
    primary = "F" if trial else "E"
    labels = dict(LABELS, F="Flexible entry + automatic management") if trial else LABELS
    if trial and "A" not in rows[0]:
        labels = {key: labels[key] for key in ("E", "F")}
    days = [r[primary] for r in rows]
    scores = {}
    if split:
        for phase, validation in [("development", False), ("validation", True)]:
            subset = [r for r in rows if (r["E"]["date"] > str(split)) == validation]
            matched = [r for r in subset if all(item["status"] != "incomplete" for item in r.values())]
            scores[phase] = dict(
                excluded=[r["E"]["date"] for r in subset if r not in matched],
                metrics={k: summary([r[k] for r in matched])[0] for k in labels},
            )
    metrics, curve = summary(days)
    return dict(
        source="adaptive_oi",
        dataset_name=name + (" [flexible entry test]" if trial else ""),
        **(dict(entry_trial=trial_comparison(rows)) if trial else {}),
        settings=s.model_dump(),
        days=days,
        metrics=metrics,
        equity_curve=curve,
        versions=labels,
        split=str(split) if split else None,
        scores=scores,
        comparisons=[
            {
                k: {
                    f: v
                    for f, v in x.items()
                    if f
                    in (
                        "status",
                        "date",
                        "expiry",
                        "reason",
                        "pnl",
                        "fees",
                        "entry_time",
                        "exit_time",
                        "bias",
                    )
                }
                for k, x in row.items()
            }
            for row in rows
        ],
        assumptions=[
            "Completed minute data only. Historical Greeks estimated from premium. OI is observed.",
            "Fill at the next minute open with modeled slippage. No historical bid/ask. Exits can exceed risk limits.",
            *(
                [
                    "E and F use the same Nifty signals and risk ceiling. Matched E/F results omit sessions incomplete in either version. Main totals use F independently.",
                    "F scores OI change and falling short premium. The 09:16 check uses actual OI and open-to-close premium. Confirmed price action supplies the entry trend before 09:36.",
                    "F can retry three times at one-minute intervals. Per-leg adverse opening fill limit is 1% of last premium, bounded by INR 0.50 and INR 3.00. Exit and adjustment rules remain unchanged.",
                    "Research only. This report cannot validate live trading.",
                ]
                if trial
                else [
                    "Comparisons exclude a session from every variant if any variant is incomplete. Unmatched E results appear separately."
                ]
            ),
        ],
    )


def replay_dataset(data, req, progress, cancel, *, futures=None, minutes=None, option_loader=None):
    dates = sorted(
        {b.timestamp.date() for b in data.spot if req.start_date <= b.timestamp.date() <= req.end_date}
    )
    if not dates:
        raise ValueError("No Nifty sessions in selection")
    trial = req.test_flexible_entry
    settings = trial_settings(req.settings) if trial else req.settings
    versions = ("E", "F") if trial else ("E",)
    rows = []
    for i, day in enumerate(dates):
        if cancel():
            raise ValueError("Cancelled")
        progress(i, len(dates), f"Adaptive replay {day}")
        try:
            prior = prior_minutes(data, day, settings, minutes)
            # Both versions receive the same historical input, including any OI recovery.
            loaded = failure = None

            def shared_loader(*args):
                nonlocal loaded, failure
                if failure is not None:
                    raise ValueError(failure)
                if loaded is None:
                    try:
                        loaded = option_loader(*args)
                    except (ValueError, RuntimeError) as exc:
                        failure = str(exc)
                        raise
                return loaded

            row = {
                k: replay_day(
                    data, day, settings, k, futures, prior, cancel, shared_loader if option_loader else None
                )
                for k in versions
            }
        except (ValueError, RuntimeError) as exc:
            if cancel():
                raise
            row = {
                k: dict(date=str(day), variant=k, status="incomplete", pnl=None, reason=str(exc))
                for k in versions
            }
        rows.append(row)
        progress(i + 1, len(dates), f"Replayed {day}")
    name = data.name
    if req.use_nearest_oi:
        for row in rows:
            for variant in row.values():
                if not variant.get("oi_history"):
                    variant.pop("expiry", None)
        expiry = rows[0]["E"].get("expiry") if len(rows) == 1 else None
        name = (
            f"Nifty {req.start_date} / {expiry} [nearest expiry OI]"
            if expiry
            else f"Nifty nearest expiry OI {req.start_date} through {req.end_date}"
        )
    result = report(name, settings, rows)
    result["use_nearest_oi"] = req.use_nearest_oi
    return result


def prior_minutes(data, day, s, minutes):
    prior = max((b for b in data.daily if b.timestamp.date() < day), key=lambda b: b.timestamp)
    if not policy.signal_settings(s).needs_previous_nifty_minutes() or prior.close <= prior.open:
        return []
    stamp = prior.timestamp.date()
    found = [b for b in data.spot if b.timestamp.date() == stamp]
    return found or (minutes(stamp) if minutes else [])
