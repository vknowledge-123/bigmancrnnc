"""Automatic spread state transitions. Execution remains owned by Executor."""

from datetime import datetime, time
from . import realtime, selling_policy as policy
from .dhan import BrokerError, limit_price, quote_fresh
from .models import Bar
from .nifty_futures import daily_series
from .nifty_bias import index_bias
from .price_action import shortcut_rejection
from .strategy import fill_price, previous_candle


def prepare(ex, request, broker, daily, now):
    s = request.settings
    if not s.auto_max_trades:
        raise ValueError("Automatic trading disabled")
    if not policy.signal_settings(s).enabled_entry_setups():
        raise ValueError("Select at least one Nifty setup")
    if request.mode == "live":
        validation = ex.store.get("backtest", request.validation_id) or {}
        scores = validation.get("scores", {})
        saved = validation.get("settings") or {}
        # Reports created before the strike selector only ever used OTM.
        if isinstance(saved, dict):
            saved = {"auto_strike_mode": "otm", **saved}
        if (
            validation.get("source") != "adaptive_oi"
            or validation.get("entry_trial") is not None
            or saved != s.model_dump()
            or not all(
                scores.get(k, {}).get("metrics", {}).get("E", {}).get("trades")
                for k in ("development", "validation")
            )
        ):
            raise ValueError(
                "Review an A-E comparison with matching settings and completed E trades in both periods before live use"
            )
    info = index_bias(
        daily, now.date(), policy.signal_settings(s), lambda ds: daily_series(ex.store, lambda: broker, ds)
    )
    prior = previous_candle(daily, now.date())
    minutes = []
    if policy.signal_settings(s).needs_previous_nifty_minutes() and prior.close > prior.open:
        minutes = broker.spot_history(prior.timestamp.date())
        if not minutes:
            raise ValueError("Previous-session Nifty minutes unavailable")
    return info, dict(
        prior_minutes=[b.model_dump(mode="json") for b in minutes],
        validation_id=request.validation_id,
        auto_used=False,
    )


def log(ex, row, stamp, decision):
    row["auto_last"] = decision
    row["message"] = decision.get("reason", decision["action"])
    ex.store.put(
        "adaptive_minute",
        row["id"] + "_" + stamp.isoformat(),
        dict(session_id=row["id"], asof=stamp.isoformat(), decision=decision, pnl=row.get("pnl")),
    )


def load_snapshot(ex, row, broker, s, stamp, ctx):
    master = broker.master()
    start = ex.clock()
    raw = broker.chain(row["expiry"])
    now = ex.clock()
    if (now - start).total_seconds() > s.quote_age_seconds or now.replace(second=0, microsecond=0) != stamp:
        raise ValueError("Stale chain. No new exposure")
    current = policy.live_rows(raw, master, row["expiry"], s)
    if not current:
        raise ValueError("No usable Dhan chain contracts")
    row["chain_received"] = now.isoformat()
    memory = ex.auto_snapshots
    key = row["id"]
    old = memory.get((key, stamp - policy.MINUTE), {})
    older = memory.get((key, stamp - 2 * policy.MINUTE), {})
    memory[key, stamp] = current
    for k in list(memory):
        if k[0] != key or k[1] < stamp - 2 * policy.MINUTE:
            memory.pop(k)
    return policy.snapshot(current, old, older, ctx)


def resolve(broker, row, plan):
    legs = broker.resolve(plan["legs"], row["expiry"])
    for l in legs:
        q = plan["short" if l["side"] < 0 else "hedge"]
        if str(l["security_id"]) != q["security_id"] or l["lot_size"] != plan["lot_size"]:
            raise ValueError("Contract or lot size changed since chain snapshot")
    return [dict(l, qty=0) for l in legs]


def stage(row, plan, action, legs, stamp):
    row.update(
        auto_stage=action,
        auto_plan=plan,
        auto_start=len(row["legs"]),
        entry_signal_time=stamp.isoformat(),
        status="preflight",
        message="Checking automatic spread",
    )
    row["legs"].extend(legs)
    if action == "original":
        row["quantity"] = plan["quantity"]


def reject(row, reason):
    action = row["auto_stage"]
    if any(l["qty"] for l in row["legs"][row["auto_start"] :]):
        row.update(exit_requested=True, exit_reason=reason, status="exiting")
    else:
        row["legs"] = row["legs"][: row["auto_start"]]
        row.update(status="open" if action == "hedge" else "closed" if action == "roll" else "skipped")
        if action == "roll":
            row.update(pnl=round(row["cash"], 2), exit_reason=reason)
    row["message"] = reason


def step_entry(ex, row, b, quotes, s):
    plan = row["auto_plan"]
    action = row["auto_stage"]
    qty = plan["quantity"]
    legs = row["legs"][row["auto_start"] :]
    now = ex.clock()
    stamp = datetime.fromisoformat(row["entry_signal_time"])
    if (now - datetime.fromisoformat(row["chain_received"])).total_seconds() > s.quote_age_seconds:
        if any(l["qty"] != l["side"] * qty for l in legs):
            return reject(row, "Chain snapshot expired before entry completed")
    if (now - stamp).total_seconds() > s.entry_window_seconds or now.strftime("%H:%M") >= s.exit_time:
        return reject(row, "Automatic entry window expired")
    if any(not quote_fresh(quotes.get(l["security_id"]), now, s.quote_age_seconds) for l in row["legs"]):
        row["message"] = "Waiting for fresh quotes on every leg"
        return
    prices = {}
    for l in legs:
        q = quotes[l["security_id"]]
        if l["qty"]:
            prices[l["role"]] = l["entry_value"] / qty
            continue
        ref = plan["short" if l["side"] < 0 else "hedge"]
        raw = q["ask" if l["side"] > 0 else "bid"]
        p = (
            limit_price(q, l["side"], l["tick_size"], s.limit_buffer_ticks)
            if row["mode"] == "live"
            else fill_price(raw, l["side"] > 0, s)
        )
        if (p - ref["price"]) * l["side"] > s.auto_max_slippage + 1e-8 or (
            q["ask"] - q["bid"]
        ) * 100 > s.max_spread_pct * q["ask"]:
            return reject(row, "Entry slippage or spread exceeds limit")
        prices[l["role"]] = p
    current = policy.limits(plan, qty, prices, s)
    if not s.min_credit <= current["credit"] < plan["width"]:
        return reject(row, "Entry credit outside limits")
    prior = row["auto_limits"] if action == "hedge" else {}
    realized = min(0, row.get("roll_cash", 0)) if action == "roll" else 0
    if (
        current["risk"] + prior.get("risk", 0) > policy.budget(s) + realized
        or max(current["capital"], prices[legs[0]["role"]] * qty + current["fees"]) + prior.get("capital", 0)
        > s.capital_limit
    ):
        return reject(row, "Entry exceeds frozen risk or capital")
    if row["status"] == "preflight":
        if row["mode"] == "live":
            ex.reconcile_positions(row, b)
            margin = b.margin(legs, qty, quotes)
            if margin["required"] > min(
                margin["available"], s.capital_limit - row.get("committed_margin", 0)
            ):
                return reject(row, "Insufficient margin for automatic spread")
            row["margin"] = margin
        row["status"] = "entering"
        ex.save(row, "auto_preflight_passed")
        return
    leg = next((l for l in legs if l["qty"] != l["side"] * qty), None)
    if leg:
        ex.send(row, leg, leg["side"] * qty - leg["qty"], "entry", b, quotes, s)
        return
    if action == "original":
        row.update(
            auto_limits=current,
            credit_cash=current["initial_credit"],
            auto_original=plan,
            opened_at=now.isoformat(),
        )
    else:
        row["auto_used"] = True
    row.update(
        status="open",
        message="Automatic spread open",
        committed_margin=row.get("committed_margin", 0) + row.get("margin", {}).get("required", 0),
    )
    row.setdefault("auto_fills", []).append(
        dict(action=action, at=now.isoformat(), prices=prices, quantity=qty)
    )
    ex.save(row, "auto_" + action + "_filled")


def resize(ex, row, b, quotes, s):
    remaining = row["auto_remaining"]
    for leg in sorted(row["legs"], key=lambda l: l["side"]):
        delta = leg["side"] * remaining - leg["qty"]
        if delta:
            ex.send(row, leg, delta, "exit", b, quotes, s)
            return
    if remaining:
        row.update(status="open", quantity=remaining, auto_used=True, message="Position reduced")
        return
    # Only replace a fully exited position after accounting for actual fills and fees.
    if row["mode"] == "live":
        ex.reconcile_positions(row, b)
    row.update(legs=[], committed_margin=0, roll_cash=row["cash"], pnl=round(row["cash"], 2))
    reason = policy.exit_check(row["cash"], row["auto_limits"], s)
    if reason:
        row.update(exit_requested=True, exit_reason=reason, status="exiting")
        return
    plan = row["auto_last"]["plan"]
    row["quantity"] = plan["quantity"]
    stage(row, plan, "roll", row["replacement_legs"], datetime.fromisoformat(row["auto_last"]["asof"]))


def evaluate(ex, row, b, s, now):
    stamp = now.replace(second=0, microsecond=0)
    if row.get("auto_minute") == stamp.isoformat():
        return
    if stamp.time() <= time(9, 15):
        return
    rows = realtime.candles(b, now.date(), now)
    ctx = policy.market(rows, stamp)
    chain = load_snapshot(ex, row, b, s, stamp, ctx)
    row["auto_minute"] = stamp.isoformat()
    if row["status"] == "armed":
        daily = [Bar.model_validate(x) for x in row["daily"]]
        prior = [Bar.model_validate(x) for x in row["prior_minutes"]]
        known, audit = policy.signal(
            rows,
            daily,
            now.date(),
            s,
            stamp,
            None,
            prior,
            cache=ex.scan_cache,
            resume=datetime.fromisoformat(row["auto_resume"]) if row.get("auto_resume") else None,
            info=row["daily_bias"],
        )
        row["entry_confirmation"] = audit
        if not known:
            return log(
                ex, row, stamp, dict(action="wait", reason=audit.get("reason") or audit["stage"], context=ctx)
            )
        if known != stamp:
            row.update(status="skipped", message="Signal window missed. No delayed entry")
            return
        quote = b.quotes().get("13")
        if not quote_fresh(quote, ex.clock(), s.quote_age_seconds, depth=False):
            raise ValueError("No fresh Nifty entry price")
        if reason := shortcut_rejection(audit, quote["ltp"]):
            row["auto_resume"] = stamp.isoformat()
            return log(ex, row, stamp, dict(action="wait", reason=reason))
        row.update(spot=quote["ltp"], bias=audit["bias"])
        choices, search = policy.choose(chain, ctx, audit["bias"], s)
        row["selection"] = search
        if not choices:
            row["status"] = "skipped"
            return log(
                ex,
                row,
                stamp,
                dict(action="skip", reason="No eligible spread. " + str(search["rejected"]), search=search),
            )
        plan = choices[0]
        stage(row, plan, "original", resolve(b, row, plan), known)
        return log(
            ex, row, stamp, dict(action="original", reason="Nifty signal confirmed", plan=plan, context=ctx)
        )
    plan = row["auto_original"]
    qty = row["quantity"]
    decision = policy.manage(plan, qty, row["auto_limits"], row["pnl"], chain, ctx, s, row["auto_used"])
    if row["auto_used"]:
        if all(chain.get(policy.identity(l), {}).get("greeks") for l in row["legs"]):
            g = {
                k: sum(l["qty"] * chain[policy.identity(l)]["greeks"][k] for l in row["legs"])
                for k in policy.GREEKS
            }
            decision.update(greeks=g, stress=policy.stress(g))
        else:
            decision.pop("greeks", None)
            decision.pop("stress", None)
            decision.update(action="hold", reason="Missing current portfolio Greeks")
    decision["asof"] = stamp.isoformat()
    log(ex, row, stamp, decision)
    action = decision["action"]
    if action == "exit":
        row.update(exit_requested=True, exit_reason=decision["reason"])
    elif action == "hedge":
        stage(row, decision["plan"], action, resolve(b, row, decision["plan"]), stamp)
    elif action in ("reduce", "roll"):
        if action == "roll":
            row["replacement_legs"] = resolve(b, row, decision["plan"])
        row.update(status="resizing", auto_remaining=decision.get("remaining", 0))


def step(ex, row, b, s, now):
    if row["status"] == "armed":
        if hasattr(b, "start_stream"):
            b.start_stream(now.date())
    else:
        quotes = ex.get_quotes(row, b, s)
        row["quotes"] = quotes
        pnl = ex.mark(row, quotes, s)
        row["pnl"] = pnl
        if pnl is not None and any(l["qty"] for l in row["legs"]):
            reason = (
                policy.exit_check(pnl, row["auto_limits"], s)
                if row.get("auto_limits")
                else "risk_limit"
                if pnl <= -policy.budget(s)
                else None
            )
            if reason:
                log(ex, row, now, dict(action="exit", reason=reason))
                row.update(exit_requested=True, exit_reason=reason)
                return
        if row["status"] in ("preflight", "entering"):
            before = row["status"]
            step_entry(ex, row, b, quotes, s)
            if (
                before != row["status"]
                and row["status"] in ("skipped", "closed", "exiting", "open")
                and row["message"] != "Automatic spread open"
            ):
                ex.save(row, "auto_rejected")
                row["auto_last"] = dict(action="rejected", reason=row["message"])
                ex.store.put(
                    "adaptive_minute",
                    row["id"] + "_" + now.isoformat(),
                    dict(session_id=row["id"], asof=now.isoformat(), decision=row["auto_last"], pnl=pnl),
                )
            return
        if row["status"] == "resizing":
            resize(ex, row, b, quotes, s)
            return
        if row["status"] != "open":
            return
    if row.get("auto_retry") and (now - datetime.fromisoformat(row["auto_retry"])).total_seconds() < 4:
        return
    try:
        evaluate(ex, row, b, s, now)
    except (BrokerError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        row["auto_retry"] = now.isoformat()
        log(ex, row, now, dict(action="blocked", reason="No new exposure. " + str(exc)))
