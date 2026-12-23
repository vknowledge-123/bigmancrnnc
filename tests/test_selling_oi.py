from datetime import timedelta
from copy import deepcopy
import pytest

from app import selling_policy as p, selling_replay as replay
from app.backtest import run_backtest
from app.dhan import BrokerError
from app.execution import Executor
from app.history import download_history
from app.models import Settings, StartRequest, HistoryRequest
from app.store import Store
from test_directional_adjustment import fixture, DAY


def settings(**kwargs):
    return Settings(
        management_mode="adaptive_oi",
        auto_setups=["sweep_bearish"],
        fee_per_order=0,
        slippage_points=0,
        turnover_cost_bps=0,
        entry_time="09:16",
        exit_time="10:20",
        **kwargs,
    )


def quote(price, delta, oi=1000):
    return dict(
        price=price,
        bid=price,
        ask=price,
        volume=1000,
        lot=65,
        oi=oi,
        iv=20,
        greeks=dict(delta=delta, gamma=0.001, theta=-1, vega=10, iv_pct=20),
    )


def market():
    ctx = dict(spot=25000, low=24980, high=25020, move=10, trend="bullish")
    raw = {
        (24850, "PE"): quote(40, -0.25),
        (24800, "PE"): quote(20, -0.10),
        (25150, "CE"): quote(40, 0.25),
        (25200, "CE"): quote(20, 0.10),
    }
    old = {k: dict(v, oi=900) for k, v in raw.items()}
    return p.snapshot(raw, old, {}, ctx), ctx


def test_no_cross_strike_or_future_oi():
    ctx = {}
    q = quote(30, 0.25)
    x = p.snapshot({(25000, "CE"): q}, {(25050, "CE"): q}, {}, ctx)
    assert x[25000, "CE"]["change"] is None and ctx["pcr"] is None


@pytest.mark.parametrize("bias,kind", [("bullish", "PE"), ("bearish", "CE")])
def test_selection_and_cost_stress(bias, kind):
    chain, ctx = market()
    s = settings(lots=20)
    plan = p.choose(chain, ctx, bias, s)[0][0]
    assert plan["quantity"] == 65 and plan["risk"] <= s.auto_risk and ctx["pcr"] is None
    p.snapshot({(25000, "CE"): quote(50, 0.5), (25000, "PE"): quote(50, -0.5)}, {}, {}, ctx)
    assert ctx["pcr"] == 1
    assert [l["side"] for l in plan["legs"]] == [1, -1]
    assert plan["legs"][0]["option_type"] == kind
    assert not p.choose(chain, ctx, bias, settings(auto_risk=100))[0]
    plan["short"]["greeks"]["vega"] = 100
    assert not p.choose(chain, ctx, bias, s)[0]
    plan["short"]["greeks"]["vega"] = 10
    plan["short"]["change"] = None
    assert not p.choose(chain, ctx, bias, s)[0]
    assert p.choose(chain, ctx, bias, s, oi=False)[0]


def test_hold_recheck_reduce_exit_and_hedge():
    chain, ctx = market()
    s = settings(auto_risk=5000)
    plan = deepcopy(p.choose(chain, ctx, "bullish", s)[0][0])
    locked = p.limits(plan, 65, plan["prices"], s)
    ctx.update(trend="bearish", spot=24970, low=24970, move=-10)
    chain[24850, "PE"].update(change=-50, premium_change=4)
    result = lambda pnl, qty=65, used=False: p.manage(plan, qty, locked, pnl, chain, ctx, s, used)
    assert result(15)["action"] == "hold"
    assert result(-50)["action"] == "hedge"
    assert result(-50, used=True)["action"] == "hold"
    assert result(-50, 130)["action"] == "reduce"
    chain[24850, "PE"]["greeks"]["delta"] = -0.65
    assert result(-50)["action"] == "exit"
    assert result(-1400, used=True)["reason"] == "stop_loss"


def test_replacement_is_farther_and_uses_remaining_budget():
    chain, ctx = market()
    s = settings(auto_risk=3000)
    plan = deepcopy(p.choose(chain, ctx, "bullish", s)[0][0])
    locked = p.limits(plan, 65, plan["prices"], s)
    ctx.update(trend="bearish", spot=24970, low=24970, move=-10)
    chain[24850, "PE"].update(change=-50, premium_change=4)
    chain[24850, "PE"]["greeks"]["delta"] = -0.45
    chain[24750, "PE"] = dict(quote(30, -0.20), change=20, prior_change=10, premium_change=-1)
    chain[24700, "PE"] = dict(quote(10, -0.09), change=20, prior_change=10, premium_change=-1)
    decision = p.manage(plan, 65, locked, -200, chain, ctx, s, False)
    assert decision["action"] == "roll" and decision["plan"]["strike"] < plan["strike"]
    assert p.manage(plan, 65, locked, -1200, chain, ctx, s, False)["action"] == "exit"


def test_rolling_arrays_and_malformed_oi():
    ds, req = fixture()

    class Fake:
        def daily(self, *args):
            return ds.daily

        def spot_history(self, *args):
            return ds.spot

        def rolling(self, r, offset, kind):
            return {
                kind.lower(): dict(
                    timestamp=[int(ds.spot[0].timestamp.timestamp())],
                    open=[10],
                    high=[11],
                    low=[9],
                    close=[10],
                    volume=[100],
                    strike=[25000 + 50 * offset],
                    spot=[25000],
                    iv=[16.2],
                    oi=self.oi,
                )
            }

    f = Fake()
    f.oi = [930]
    history = HistoryRequest(
        session_date=DAY,
        expiry_date="2026-12-01",
        mapping_confirmed=True,
        historical_lot_size=65,
        strike_range=1,
    )
    load = lambda: download_history(f, history, lambda *a: None, lambda: False)
    row = load().options[0]
    assert (row.oi, row.iv, row.spot) == (930, 16.2, 25000)
    f.oi = [10, 20]
    with pytest.raises(BrokerError):
        load()


def test_historical_replay_prices_and_missing_oi(monkeypatch):
    ds, req = fixture()
    req.settings = settings(auto_risk=6000, max_daily_loss=6000, auto_max_slippage=2)
    known = ds.spot[10].timestamp
    monkeypatch.setattr(p, "signal", lambda *a, **kw: (known, dict(bias="bearish")))
    for b in ds.options:
        b.oi = 1000
        b.volume = 100

    def replay_one():
        return run_backtest(ds, req)["days"][0]

    r = replay_one()
    assert r["status"] == "closed", r["reason"]
    assert r["entry_time"].endswith("09:25:01+05:30")
    assert r["legs"][0]["entry"] == 10 and r["legs"][1]["entry"] == 30
    assert len(r["management_log"]) == 55
    for b in ds.options:
        if b.timestamp >= known:
            b.oi = 42
    assert replay_one()["selection"] == r["selection"]
    for b in ds.options:
        b.oi = None
    assert replay_one()["status"] == "incomplete"


def test_matched_dates():
    rows = []
    for i in range(3):
        rows.append(
            {k: dict(date=str(DAY + timedelta(days=i)), status="skipped", pnl=None) for k in replay.LABELS}
        )
    rows[0]["A"]["status"] = "incomplete"
    r = replay.report("test", settings(), rows, DAY + timedelta(days=1))
    assert r["scores"]["development"]["metrics"]["E"]["sessions"] == 1
    assert r["scores"]["validation"]["metrics"]["A"]["sessions"] == 1
    assert r["scores"]["development"]["excluded"] == [str(DAY)]


@pytest.mark.parametrize("mode", ["otm", "atm", "itm", "atm_itm"])
def test_paper_execution_live_block_and_replay_clock(tmp_path, monkeypatch, mode):
    ds, _ = fixture()
    now = [ds.spot[9].timestamp]
    chain, ctx = market()
    chain.update(
        {(24950, "CE"): quote(125, 0.62), (25000, "CE"): quote(95, 0.51), (25050, "CE"): quote(72, 0.39)}
    )

    class Broker:
        account = "sim"

        def expiries(self):
            return ["2026-12-01"]

        def daily(self, *a):
            return ds.daily

        def spot_history(self, *a):
            return ds.spot

        def resolve(self, legs, expiry):
            return [
                dict(l, security_id=str(l["strike"]), expiry=str(expiry), lot_size=65, tick_size=0.05)
                for l in legs
            ]

        def master(self):
            return self.resolve([dict(strike=k, option_type=t) for k, t in chain], "2026-12-01")

        def quotes(self, *a):
            def q(value):
                return dict(
                    ltp=value, bid=value, ask=value, time=now[0].isoformat(), received_at=now[0].isoformat()
                )

            return {"13": q(25000), **{str(k): q(v["price"]) for (k, t), v in chain.items()}}

        def chain(self, *a):
            return dict(
                oc={
                    str(k): {
                        t.lower(): dict(
                            security_id=str(k),
                            last_price=v["price"],
                            top_bid_price=v["bid"],
                            top_ask_price=v["ask"],
                            oi=v["oi"],
                            volume=100,
                            greeks=v["greeks"],
                            implied_volatility=16,
                        )
                    }
                    for (k, t), v in chain.items()
                }
            )

    b = Broker()
    ex = Executor(Store(tmp_path), lambda: b, lambda: now[0])
    ex.get_quotes = b.quotes
    req = StartRequest(
        mode="live", settings=settings(auto_strike_mode=mode), expiry="2026-12-01", live_confirmation="LIVE"
    )
    with pytest.raises(ValueError, match="comparison"):
        ex.arm(req)
    req.mode = "paper"
    row = ex.arm(req)
    monkeypatch.setattr(
        p,
        "signal",
        lambda *a, **kw: (
            (None, dict(stage="waiting"))
            if now[0].minute == 24
            else (ds.spot[10].timestamp, dict(bias="bearish"))
        ),
    )
    ex.step(row)
    now[0] += timedelta(minutes=1)
    for _ in range(3):
        ex.step(row)
    assert not row["orders"]
    now[0] += timedelta(seconds=1)
    for _ in range(4):
        ex.step(row)
    assert row["status"] == "open", row
    assert [o["delta"] for o in row["orders"]] == [65, -65]
    assert (
        row["auto_original"]["strike"] == {"otm": 25150, "atm": 25000, "itm": 24950, "atm_itm": 25000}[mode]
    )
    now[0] = now[0].replace(hour=10, minute=20)
    for _ in range(3):
        ex.step(row)
    assert row["status"] == "closed" and not any(l["qty"] for l in row["legs"])


def test_v1_paper_retries_only_unfilled_rejections(tmp_path):
    from test_adaptive_management import setup_adaptive_paper

    ex, b, row, s, now, price, _ = setup_adaptive_paper(tmp_path)
    price[0] = 25
    ex.step(row)
    rejected = ex.store.get("session", row["hedge_id"])
    now[0] += timedelta(seconds=1)
    ex.step(rejected)
    assert rejected["status"] == "skipped" and not rejected["orders"]
    ex.step(row)
    assert len(ex.store.list("session")) == 2
    price[0] = 40
    b.spot_history(DAY)[61].high = 25040
    b.spot_history(DAY)[61].close = 25038
    now[0] += timedelta(minutes=1)
    ex.step(row)
    second = ex.store.get("session", row["hedge_id"])
    assert second["id"] != rejected["id"]
    for _ in range(3):
        ex.step(second)
    assert second["status"] == "open"
    now[0] += timedelta(minutes=1)
    ex.step(row)
    assert len(ex.store.list("session")) == 3


def test_real_stock_signal_matches_automatic_selling():
    from app.nifty_bias import first_entry, index_bias

    ds, _ = fixture()
    ds.spot[0].high = 25210
    ds.spot[0].close = 25205
    ds.spot[1].open = 25205
    ds.spot[1].high = 25205
    ds.spot[1].close = 24989
    ds.spot[1].low = 24985
    s = settings()
    s.auto_setups = ["early_high_rejection"]
    cfg = p.signal_settings(s)
    stamp = ds.spot[2].timestamp
    signal, audit = p.signal(ds.spot, ds.daily, DAY, s, stamp, None, [])
    expected, _ = first_entry(
        ds.spot,
        ds.daily,
        DAY,
        cfg.nifty,
        asof=stamp,
        bias_info=index_bias(ds.daily, DAY, cfg),
        opening_setups=True,
        allowed_setups=cfg.enabled_entry_setups(),
        round_entry=True,
    )
    assert signal == expected == stamp and audit["bias"] == "bearish"
    assert p.signal(ds.spot, ds.daily, DAY, s, stamp - timedelta(seconds=1), None, [])[0] is None
    s.auto_setups = []
    assert p.signal(ds.spot, ds.daily, DAY, s, stamp, None, [])[0] is None
