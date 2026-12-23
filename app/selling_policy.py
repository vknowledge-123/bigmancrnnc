"""Nifty spread research policy shared by replay, paper and live. No order I/O."""

from collections import Counter
from datetime import timedelta
from math import isfinite

from .adaptive_greeks import estimated_greeks
from .market_context import closed_minutes
from .nifty_bias import first_entry, index_bias
from .stock_models import StockSettings, ENTRY_SETUPS
from .strategy import trading_cost, fill_price, strikes

MINUTE = timedelta(minutes=1)
GREEKS = ("delta", "gamma", "theta", "vega")
WIDTHS = (50, 100, 150, 200)


def signal_settings(s):
    nifty = s.model_copy(
        update=dict(
            bias_rule_version=2,
            pa_pattern_version=2,
            entry_confirmation="price_action",
            pa_timeframe_minutes=1,
        )
    )
    return StockSettings(
        engine="nifty50",
        nifty=nifty,
        opening_setups_version=1,
        entry_setups=list(ENTRY_SETUPS) if s.auto_setups is None else s.auto_setups,
    )


def signal(spot, daily, day, s, until, futures, prior, *, cache=None, resume=None, info=None):
    profile = signal_settings(s)
    bias = info or index_bias(daily, day, profile, futures)
    if profile.needs_previous_nifty_minutes() and not prior:
        last = max((b for b in daily if b.timestamp.date() < day), key=lambda b: b.timestamp)
        if last.close > last.open:
            raise ValueError("Previous Nifty minutes required for early low rejection")
    return first_entry(
        spot,
        daily,
        day,
        profile.nifty,
        asof=until,
        bias_info=bias,
        opening_setups=True,
        allowed_setups=profile.enabled_entry_setups(),
        early_low_version=profile.early_low_rule_version,
        previous_minutes=prior,
        early_low_trend_rule=profile.early_low_trend_rule,
        round_entry=profile.use_index_rules(),
        scan_cache=cache,
        resume_after=resume,
    )


def market(spot, known):
    rows = closed_minutes(spot, known.date(), known)
    if not rows:
        raise ValueError("No closed Nifty candle")
    fast = slow = rows[0].close
    for b in rows:
        prev_fast, prev_slow = fast, slow
        fast += (b.close - fast) * 0.2
        slow += (b.close - slow) / 11
    trend = None
    if len(rows) >= 21:
        for bias, sign in [("bullish", 1), ("bearish", -1)]:
            if all(
                sign * x > 0
                for x in (fast - slow, slow - prev_slow, b.close - fast, rows[-2].close - prev_fast)
            ):
                trend = bias
    return dict(
        known=known.isoformat(),
        spot=b.close,
        low=min(x.low for x in rows),
        high=max(x.high for x in rows),
        trend=trend,
        ema9=fast,
        ema21=slow,
        move=b.close - (rows[-2].close if len(rows) > 1 else b.open),
    )


def snapshot(raw, previous, older, context):
    # Keys are (actual strike, CE/PE) in a single expiry, never rolling offsets.
    chain = {}
    totals = Counter()
    paired = {
        k
        for k, kind in raw
        if (k, "CE") in raw
        and (k, "PE") in raw
        and raw[k, "CE"].get("oi") is not None
        and raw[k, "PE"].get("oi") is not None
    }
    for key, q in raw.items():
        p = previous.get(key, {})
        a = older.get(key, {})

        def change(x, y, field):
            if x.get(field) is not None and y.get(field) is not None:
                return x[field] - y[field]

        chain[key] = dict(
            q,
            change=change(q, p, "oi"),
            prior_change=change(p, a, "oi"),
            premium_change=change(q, p, "price"),
            iv_change=change(q, p, "iv"),
        )
        if key[0] in paired:
            totals[key[1]] += q["oi"]
    context.update(pcr=totals["PE"] / totals["CE"] if totals["CE"] else None, paired_strikes=len(paired))
    return chain


def history_quotes(by_minute, context, known, s, expiry, include=None):
    def rows(stamp, greeks=False):
        out = {}
        for key, b in by_minute.get(stamp, {}).items():
            if include is not None and key not in include:
                continue
            g = None
            if greeks:
                try:
                    g = estimated_greeks(context["spot"], b.strike, b.close, expiry, known, b.option_type, s)
                except (ValueError, ArithmeticError):
                    pass
            out[key] = dict(
                candle_open=b.open,
                price=b.close,
                bid=b.close,
                ask=b.close,
                volume=b.volume,
                oi=b.oi,
                iv=b.iv or (g and g["iv_pct"]),
                reported_iv=b.iv,
                greeks=g,
                lot=b.lot_size,
            )
        return out

    return snapshot(rows(known - MINUTE, True), rows(known - 2 * MINUTE), rows(known - 3 * MINUTE), context)


def live_rows(chain, master, expiry, s):
    contracts = {(int(x["strike"]), x["option_type"]): x for x in master if x["expiry"] == str(expiry)}
    out = {}
    for strike, pair in chain.get("oc", {}).items():
        for kind in ("PE", "CE"):
            try:
                if not float(strike).is_integer():
                    continue
                key = int(float(strike)), kind
                leg = contracts[key]
                row = pair[kind.lower()]
                if str(row["security_id"]) != str(leg["security_id"]):
                    continue
                g = {k: float(row["greeks"][k]) for k in GREEKS}
                if (
                    not all(map(isfinite, g.values()))
                    or not 0 < g["delta"] * (1 if kind == "CE" else -1) <= 1
                ):
                    continue
                if g["gamma"] < 0 or g["vega"] < 0:
                    continue
                v = {
                    k: float(row[f])
                    for k, f in [
                        ("bid", "top_bid_price"),
                        ("ask", "top_ask_price"),
                        ("price", "last_price"),
                        ("oi", "oi"),
                        ("volume", "volume"),
                        ("iv", "implied_volatility"),
                    ]
                }
                if (
                    not all(isfinite(x) and x >= 0 for x in v.values())
                    or min(v["price"], v["bid"], v["iv"]) <= 0
                ):
                    continue
                if v["bid"] > v["ask"] or 100 * (v["ask"] - v["bid"]) > s.max_spread_pct * v["ask"]:
                    continue
                out[key] = dict(v, greeks=g, lot=leg["lot_size"], security_id=str(leg["security_id"]))
            except (KeyError, ValueError, TypeError, OverflowError):
                continue
    return out


def identity(leg):
    return leg["strike"], leg["option_type"]


def exposure(legs, chain, qty):
    return {k: sum(l["side"] * qty * chain[identity(l)]["greeks"][k] for l in legs) for k in GREEKS}


def stress(g):
    # Scenario amounts, not a guaranteed bound. 50 index points and +2 IV points.
    return dict(
        gamma=max(0, -g["gamma"] * 1250), vega=max(0, -g["vega"] * 2), directional=abs(g["delta"]) * 50
    )


def budget(s):
    return min(s.auto_risk, s.max_daily_loss, s.capital_limit)


def acceptable(g, s):
    x = stress(g)
    return (
        x["gamma"] <= budget(s) * s.auto_gamma_loss_pct / 100
        and x["vega"] <= budget(s) * s.auto_vega_loss_pct / 100
    )


def entry_allowance(premium):
    """Research only. Freeze each adverse fill limit before reading an entry open."""
    return min(3.0, max(0.50, 0.01 * premium))


def amounts(legs, prices, qty, s, allowances=None):
    credit = -sum(l["side"] * prices[l["role"]] for l in legs)
    width = abs(legs[0]["strike"] - legs[1]["strike"])
    fees = sum(trading_cost(p, qty, s) for p in prices.values())
    exit_buffer = 2 * s.auto_max_slippage
    if allowances:
        exit_buffer = max(exit_buffer, sum(allowances.values()))
    reserve = fees + qty * exit_buffer
    return dict(
        credit=credit,
        fees=fees,
        width=width,
        reserve=reserve,
        risk=(width - credit) * qty + fees + reserve,
        capital=width * qty + fees + reserve,
    )


def opening_strikes(spot, bias, mode):
    """Fixed Nifty grid from the completed spot candle, independent of missing option quotes."""
    atm = int((spot + 25) // 50) * 50
    itm = atm + (50 if bias == "bullish" else -50)
    return {k: label for k, label in ((atm, "atm"), (itm, "itm")) if mode in (label, "atm_itm")}


def choose(
    chain,
    ctx,
    bias,
    s,
    *,
    oi=True,
    available=None,
    cap=None,
    lots=None,
    farther=None,
    baseline=False,
    adjustment=False,
    flexible=False,
):
    if flexible and (baseline or adjustment or not oi):
        raise ValueError("Flexible entry is restricted to original OI spread selection")
    reasons = Counter()
    candidates = []
    bullish = bias == "bullish"
    kind = "PE" if bullish else "CE"
    sign = 1 if bullish else -1
    # Only change the original short. Risk-reducing hedges and rolls still search farther OTM.
    mode = "otm" if baseline or adjustment else s.auto_strike_mode
    targets = opening_strikes(ctx["spot"], bias, mode)
    if mode == "atm_itm" and ctx["trend"] != bias:
        targets = {k: label for k, label in targets.items() if label == "atm"}
        reasons["ITM requires aligned Nifty trend"] += 1
    delta_min, delta_max = (0.25, 0.75) if targets else (0.15, 0.35)
    for k in targets:
        if (k, kind) not in chain:
            reasons["missing requested short"] += 1
    level = ctx["low" if bullish else "high"]
    funds = budget(s) if available is None else min(budget(s), available)
    space = s.capital_limit if cap is None else min(s.capital_limit, cap)
    fixed = None
    if baseline and s.selection_mode == "points":
        fixed = strikes(ctx["spot"], bias, s.model_copy(update={"strategy": "credit_spread"}))[1]["strike"]
    for (k, typ), short in chain.items():
        if typ != kind or abs(ctx["spot"] - k) > s.delta_scan_distance:
            continue
        if targets and k not in targets:
            continue
        if not targets and (ctx["spot"] - k) * sign <= 0:
            continue
        if farther is not None and (farther - k) * sign <= 0:
            continue
        g = short["greeks"]
        if not g or not short["iv"]:
            reasons["missing Greeks or IV"] += 1
            continue
        delta = abs(g["delta"])
        if baseline:
            if s.selection_mode == "delta" and abs(delta - s.near_delta) > s.delta_tolerance:
                continue
            if fixed is not None and k != fixed:
                continue
        elif not delta_min <= delta <= delta_max:
            reasons["outside delta band"] += 1
            continue
        if (s.structure_filter or (not baseline and not targets)) and (
            level - k
        ) * sign <= s.structure_buffer:
            reasons["inside swept level"] += 1
            continue
        evidence = {}
        if flexible:
            if not short["oi"] or short["oi"] < 0:
                reasons["missing short OI"] += 1
                continue
            change = short["premium_change"]
            if ctx.get("opening_minute"):
                # Observed open to close, never a made-up prior close or prior OI.
                change = short["price"] - short["candle_open"]
            elif short["change"] is None or change is None:
                reasons["missing consecutive OI"] += 1
                continue
            evidence = dict(
                premium_move=change,
                premium_basis="open to close" if ctx.get("opening_minute") else "close to close",
                premium_score=0.15 if change < 0 else -0.15 if change > 0 else 0.0,
            )
        elif oi:
            if short["change"] is None or short["premium_change"] is None:
                reasons["missing consecutive OI"] += 1
                continue
            if (
                mode == "atm_itm"
                and targets[k] == "itm"
                and (short["change"] <= 0 or short["premium_change"] >= 0)
            ):
                reasons["ITM needs rising OI and falling premium"] += 1
                continue
            if (
                short["oi"] <= 0
                or short["change"] < 0
                or short["premium_change"] > 0
                and sign * ctx["move"] < 0
            ):
                reasons["OI or premium conflicts with price action"] += 1
                continue
        for width in [s.wing_width] if baseline else WIDTHS:
            h = k - sign * width
            hedge = chain.get((h, kind))
            if not hedge or not hedge["greeks"] or short["lot"] != hedge["lot"] or short["lot"] <= 1:
                reasons["missing exact liquid hedge"] += 1
                continue
            if min(short["volume"], hedge["volume"]) <= 0 or (oi and not hedge["oi"]):
                reasons["insufficient volume or hedge OI"] += 1
                continue
            legs = [
                dict(role="put_hedge" if bullish else "call_hedge", strike=h, option_type=kind, side=1),
                dict(role="short_put" if bullish else "short_call", strike=k, option_type=kind, side=-1),
            ]
            prices = {
                l["role"]: fill_price(chain[identity(l)]["ask" if l["side"] > 0 else "bid"], l["side"] > 0, s)
                for l in legs
            }
            lot = short["lot"]
            allowances = (
                {leg["role"]: entry_allowance(chain[identity(leg)]["price"]) for leg in legs}
                if flexible
                else None
            )
            one = amounts(legs, prices, lot, s, allowances)
            if not s.min_credit <= one["credit"] < width:
                reasons["credit outside limits"] += 1
                continue
            maxlots = min(s.lots, lots or s.lots)
            for count in range(maxlots, 0, -1):
                qty = count * lot
                risk = amounts(legs, prices, qty, s, allowances)
                greeks = exposure(legs, chain, qty)
                if (
                    risk["risk"] > funds
                    or risk["capital"] > space
                    or hedge["price"] * qty + risk["fees"] > space
                ):
                    reasons["risk or capital limit"] += 1
                    continue
                if not baseline and not acceptable(greeks, s):
                    reasons["gamma or vega stress"] += 1
                    continue
                if not baseline and greeks["delta"] * sign <= 0:
                    reasons["wrong directional exposure"] += 1
                    continue
                consistent = oi and (short["change"] or 0) > 0 and (short["prior_change"] or 0) > 0
                target = (
                    s.profit_target_pct
                    if baseline
                    else min(
                        s.profit_target_pct,
                        30
                        if ctx["trend"] == bias and (consistent or not oi)
                        else 20
                        if ctx["trend"] and ctx["trend"] != bias
                        else 25,
                    )
                )
                quality = (risk["credit"] * qty - risk["fees"] - risk["reserve"]) / risk["risk"]
                if quality <= 0:
                    reasons["credit does not cover costs"] += 1
                    continue
                penalty = sum(stress(greeks).values()) / budget(s)
                preferred_delta = 0.25 if not targets else (0.60 if targets[k] == "itm" else 0.50)
                oi_score = 0.0
                if oi:
                    relative = (short["change"] or 0) / max(1, short["oi"]) * 10
                    oi_score = 0.05 * bool(consistent) + 0.05 * max(-1, min(1, relative))
                score = (
                    quality
                    - 0.15 * penalty
                    - abs(delta - preferred_delta)
                    + min(0.05, greeks["theta"] / budget(s))
                    + oi_score
                    + evidence.get("premium_score", 0)
                )
                if baseline:
                    score = -abs(delta - s.near_delta)
                candidates.append(
                    dict(
                        legs=legs,
                        quantity=qty,
                        lot_size=lot,
                        prices=prices,
                        greeks=greeks,
                        strike=k,
                        bias=bias,
                        level=level,
                        target_pct=target,
                        score=score,
                        **(
                            dict(entry_limits=allowances, evidence=dict(evidence, oi_score=oi_score))
                            if flexible
                            else {}
                        ),
                        strike_mode=mode,
                        moneyness=targets.get(k, "otm"),
                        short=short,
                        hedge=hedge,
                        stress=stress(greeks),
                        **risk,
                    )
                )
                # A smaller adjustment may reduce net delta even when the
                # largest affordable adjustment would reverse the exposure.
                if lots is None:
                    break
    candidates.sort(key=lambda c: (-c["score"], c["width"], c["strike"]))
    return candidates, dict(
        candidates=len(candidates),
        rejected=dict(reasons),
        context=ctx,
        strike_mode=mode,
        requested_strikes=list(targets),
    )


def limits(plan, qty, prices, s):
    values = amounts(plan["legs"], prices, qty, s, plan.get("entry_limits"))
    credit = values["credit"] * qty
    return dict(
        stop=min(budget(s), credit * s.stop_loss_pct / 100),
        target=credit * plan["target_pct"] / 100,
        initial_credit=credit,
        **values,
    )


def exit_check(pnl, locked, s):
    if pnl <= -s.max_daily_loss:
        return "daily_loss"
    if pnl <= -locked["stop"]:
        return "stop_loss"
    if pnl >= locked["target"]:
        return "profit_target"
    return None


def manage(plan, qty, locked, pnl, chain, ctx, s, used):
    """Only completed observations. A rejection does not spend the adjustment."""
    result = dict(action="hold", reason="No confirmed adverse move", context=ctx)

    def finish(action, reason, **kw):
        return dict(result, action=action, reason=reason, **kw)

    if pnl is None:
        return finish("hold", "No fresh group valuation")
    if reason := exit_check(pnl, locked, s):
        return finish("exit", reason)
    if any(not chain.get(identity(l), {}).get("greeks") for l in plan["legs"]):
        return finish("hold", "Missing current Greeks. New risk blocked")
    g = exposure(plan["legs"], chain, qty)
    result.update(greeks=g, stress=stress(g))
    if used or not s.auto_max_adjustments:
        return finish("hold", "Adjustment limit reached")
    if pnl >= 0:
        return finish("hold", "Position is not losing")
    bull = plan["bias"] == "bullish"
    opposite = "bearish" if bull else "bullish"
    broken = ctx["spot"] < plan["level"] if bull else ctx["spot"] > plan["level"]
    q = chain[identity(plan["legs"][1])]
    delta = abs(q["greeks"]["delta"])
    result.update(
        short_delta=delta,
        oi_change=q["change"],
        premium_change=q["premium_change"],
        iv_change=q["iv_change"],
        broken=broken,
    )
    if ctx["trend"] != opposite and not broken:
        return result
    if q["change"] is None or q["premium_change"] is None:
        return finish("exit" if broken and delta >= 0.5 else "hold", "No comparable OI or premium history")
    deterioration = dict(
        oi_falling=q["change"] < 0,
        premium_rising=q["premium_change"] > 0,
        delta_rising=delta >= max(0.40, abs(plan["short"]["greeks"]["delta"]) + 0.05),
        gamma_worse=g["gamma"] < plan["greeks"]["gamma"] * 1.25,
        iv_expanding=(q["iv_change"] or 0) > 0 and g["vega"] < 0,
    )
    result["evidence"] = deterioration
    if not (
        deterioration["premium_rising"]
        and (
            deterioration["oi_falling"]
            or deterioration["delta_rising"]
            or broken
            and sum(deterioration.values()) >= 2
        )
    ):
        return finish("hold", "Waiting for premium and risk confirmation")
    if broken and delta >= 0.60:
        return finish("exit", "Level lost with short delta at least 0.60")
    if qty >= 2 * plan["lot_size"] and (broken or not acceptable(g, s)):
        remaining = (qty // plan["lot_size"] // 2) * plan["lot_size"]
        return finish("reduce", "Reduce threatened spread by whole lots", remaining=remaining)
    # Require even the conservative sum of independent spread losses to fit.
    # Test combined adverse shock and both stress limits, not just delta.
    options, audit = choose(
        chain,
        ctx,
        opposite,
        s,
        adjustment=True,
        available=budget(s) - locked["risk"],
        cap=s.capital_limit - locked["capital"],
        lots=qty // plan["lot_size"],
    )
    result["hedge_search"] = audit
    rejected = Counter()
    audit["portfolio_rejections"] = rejected
    for candidate in options:
        if (candidate["strike"] - plan["strike"]) * (1 if bull else -1) <= 0:
            rejected["overlapping short strikes"] += 1
            continue
        after = {k: g[k] + candidate["greeks"][k] for k in GREEKS}
        if abs(after["delta"]) > 0.9 * abs(g["delta"]) or not acceptable(after, s):
            rejected["insufficient delta reduction or excessive gamma/vega"] += 1
            continue
        if sum(stress(after).values()) + candidate["fees"] + candidate["reserve"] >= sum(stress(g).values()):
            rejected["combined stress plus costs"] += 1
            continue
        return finish(
            "hedge", "Ordered opposite spread reduces delta and combined stress", plan=candidate, after=after
        )
    if not broken:
        return finish("hold", "No risk-reducing hedge. Recheck next minute")
    # An exit mark already includes projected closing costs. Check again after closure.
    replacements, audit = choose(
        chain,
        ctx,
        plan["bias"],
        s,
        adjustment=True,
        available=budget(s) + pnl,
        lots=qty // plan["lot_size"],
        farther=plan["strike"],
    )
    result["roll_search"] = audit
    for candidate in replacements:
        if abs(candidate["greeks"]["delta"]) >= abs(g["delta"]) or sum(candidate["stress"].values()) >= sum(
            stress(g).values()
        ):
            continue
        return finish("roll", "Close first and recheck realized loss before replacement", plan=candidate)
    return finish("exit", "Level invalidated and no acceptable adjustment")
