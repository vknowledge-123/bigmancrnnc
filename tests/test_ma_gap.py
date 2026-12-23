from datetime import timedelta

import pytest

from app import bitcoin, gas_api
from app.ma_gap import GapSettings, Mix, indicator_bars
from app.ma_replay import compare, run_mode
from app.ma_service import Research
from app.store import Store
from test_api_dhan import client as client
import test_bitcoin as btc
import test_natural_gas as gas
from test_nifty_signals import M, OPEN, candle, signal

DAY = timedelta(days=1)


def bar(i, c=100, o=100, h=101, l=99):
    return candle(i, o, h, l, c)


def stamp(i):
    return (OPEN + i * M).isoformat()


def test_math_and_wilder_atr():
    mix = Mix(GapSettings(source="close"), 3)
    for i in range(-500, 0):
        p = mix.update(bar(i * 3))
    assert p["blend"] == 0 and p["atr"] == 2
    p = mix.update(bar(0, c=110, h=111))
    parts = [
        100 * (2 - 20 / 27) / (100 + 20 / 27),
        100 * (20 / 21 - 20 / 56) / (100 + 20 / 56),
        100 * 0.15 / 100.05,
        100 * 9.5 / 100.5,
    ]
    assert p["parts"] == pytest.approx(parts)
    assert p["blend"] == pytest.approx(sum(parts) / 4)
    assert p["atr"] == pytest.approx((2 * 13 + 12) / 14)
    assert (p["known_at"], p["marker"], p["cross"], p["trend"]) == (stamp(3), stamp(2), 1, 1)
    assert mix.update(bar(3, c=80, l=79))["cross"] == -1


def test_enabled_components_and_default_ohlc4():
    s = GapSettings(ema1=False, ema2=False, sma=False, length=2, atr=1)
    mix = Mix(s, 5)
    assert mix.update(bar(0)) is None
    p = mix.update(bar(5, c=110, h=111))
    assert p["blend"] == pytest.approx(100 * 2.5 / 102.5)
    assert p["known_at"] == stamp(10) and p["marker"] == stamp(5)
    with pytest.raises(ValueError):
        GapSettings(fast1=26)
    with pytest.raises(ValueError):
        GapSettings(ema1=False, ema2=False, sma=False, price=False)


def test_three_minute_complete_buckets_only():
    rows = [bar(0, c=99), bar(1, h=104), bar(2, c=101, l=97), bar(3, h=130)]
    assert indicator_bars(rows[:2], True) == []
    (b,) = indicator_bars(rows, True)
    assert (b.timestamp, b.open, b.high, b.low, b.close) == (OPEN, 100, 104, 97, 101)
    assert indicator_bars(rows, False) == rows
    with pytest.raises(ValueError):
        indicator_bars(rows[:2] + rows[3:], True)


def point(i, d, trend=1):
    return dict(
        known_at=stamp(i), cross=d, blend=d, trend=trend, atr=2, low=95, high=105, open=100, close=100 + d
    )


def base(i=4, d=1):
    return dict(known_at=stamp(i), stop=100 - 5 * d, direction=d, setup="Liquidity")


@pytest.mark.parametrize("d", [1, -1])
def test_one_minute_setup_waits_for_completed_three_minute_confirmation(d):
    rows = [bar(i) for i in range(8)]
    points = [point(3, -d, d * 2), point(6, d)]

    def replay(mode="both", limit=8, first=4, **kw):
        return run_mode(rows[:limit], True, points, None, base(first, d), GapSettings(**kw), mode, False)

    assert not replay(limit=5)["trades"]
    assert replay(limit=5)["waiting"]
    assert replay(limit=6)["pending"]["known_at"] == stamp(6)
    (t,) = replay()["trades"]
    assert t["original"] == stamp(4) and t["entry_time"] == stamp(6)
    assert replay("existing")["trades"][0]["entry_time"] == stamp(4)
    assert replay("momentum")["trades"][0]["reading_at"] == stamp(3)
    assert replay("gap")["trades"][0]["direction"] == -d
    assert replay("either", first=3)["events"][0]["kind"] == "Conflict"
    assert not replay(window=1)["trades"]
    rows[4] = bar(4, l=95, h=105)
    assert replay()["events"][0]["kind"] == "Setup invalidated"
    assert not replay()["trades"]


def test_sl_ambiguity_reentry_and_costs():
    rows = [bar(i) for i in range(9)]
    rows[4] = bar(4, h=110, l=95)
    rows[5] = bar(5, c=99)
    rows[6] = bar(6, c=102, h=103)
    rows[7] = bar(7, c=110, h=112)
    s = GapSettings(exits="atr", units=3, slippage=0.25, costs=1)
    a, b = run_mode(rows, True, [point(3, 1)], None, base(), s, "existing", True)["trades"]
    assert a["reason"] == "SL" and a["net"] == pytest.approx(-2.25 * 3 - 1)
    assert b["reason"] == "TG" and b["entry_time"] == stamp(7)
    assert b["net"] == pytest.approx(7.75 * 3 - 1)
    assert (
        len(
            run_mode(
                rows, True, [point(3, 1)], None, base(), s.model_copy(update={"limit": 1}), "existing", True
            )["trades"]
        )
        == 1
    )


def test_incremental_matches_replay_and_invalidates_corrected_bars(tmp_path):
    db = Store(tmp_path)
    research = Research(None, db)
    warm = [bar(i * 3) for i in range(-500, 0)]
    rows = [bar(0), bar(3, c=103, h=104)]

    def compute(live, contract="spot", n=2):
        return research.calculate("nifty", contract, OPEN.date(), GapSettings(), warm, rows[:n], live)[1]

    old = compute(True, n=1)
    full = compute(True)
    assert full[:1] == old and full == compute(False)
    rows[1] = bar(3, c=97, l=96)
    revised = compute(True)
    assert revised != full and revised == compute(False)
    assert compute(False, "other") == revised and len(db.list("ma_mix_bars")) == 2
    warm[-1] = bar(-3, c=99)
    assert compute(False) != revised


def test_comparison_excludes_missing_history():
    assert compare([])["rows"][0]["net"] is None
    summary = compare(
        [
            {},
            dict(
                mix=dict(
                    comparable=True,
                    closed={m: [-2, 3, -4, 5] for m in ("existing", "both", "gap", "either", "momentum")},
                )
            ),
        ]
    )
    row = summary["rows"][0]
    assert summary["included"] == summary["excluded"] == 1
    assert (row["trades"], row["drawdown"], row["win_rate"], row["net"]) == (4, 4, 50, 2)


def test_nifty_api_reuses_minutes_and_preserves_original_strategy(client):
    c, app = client
    day = OPEN.date() + 3 * DAY
    for off in range(-1, 4):
        start = OPEN + off * DAY
        app.state.signal_charts.data.chunk(
            f"v1:NIFTY:minute:{start.date()}:{start.date()}",
            lambda: [candle(1440 * off + i, c=25000) for i in range(375)],
        )
    result = dict(
        sessions=[dict(date=str(day), trades=[], status="complete", chart_signal=signal(4 + 3 * 1440))]
    )
    app.state.store.put("nifty_buy_result", "test", result)
    url = "/api/ma-gap/nifty/"
    assert c.get(url + "settings").json()["mode"] == "existing"
    assert c.post(url + "settings", json={"mode": "invalid"}).status_code == 422
    assert c.post(url + "settings", json={"mode": "both"}).status_code == 200
    assert c.get("/api/ma-gap/bitcoin/settings").json()["mode"] == "existing"
    data = c.post(url + "backtest", json={"run": "test"}).json()
    assert "candles" in data, str(data)[:300]
    assert len(data["candles"]) == 375
    assert len(data["prior_candles"]) == 375
    assert data["prior_candles"][0]["time"] == stamp(2 * 1440)
    assert data["prior_candles"][-1]["time"] == stamp(2 * 1440 + 374)
    assert len(data["mix"]["history"]) == 125
    assert data["mix"]["history"][-1]["known_at"] == stamp(2 * 1440 + 375)
    assert len(data["mix"]["points"]) == 125 and data["mix"]["warmup"] == 500
    assert data["signals"][0]["known_at"] == stamp(4 + 3 * 1440)
    assert data["mix"]["closed"]["existing"] == [-2]
    assert not data["mix"]["selected"]["trades"]
    assert c.post(url + "compare", json={"run": "test"}).json()["comparison"] == data["comparison"]
    assert app.state.store.get("nifty_buy_result", "test") == result
    c.post("/api/logout", json={})
    assert c.get(url + "settings").status_code == 401


@pytest.mark.parametrize("complete", [True, False])
def test_live_nifty_previous_friday_is_context_only(client, monkeypatch, complete):
    c, app = client
    charts = app.state.signal_charts
    monday = OPEN - DAY
    friday = monday - 3 * DAY
    calls = []

    def offline():
        calls.append(1)
        raise ValueError("No earlier history available")

    monkeypatch.setattr(charts, "broker", offline)
    d = friday.date()
    charts.data.chunk(
        f"v1:NIFTY:minute:{d}:{d}", lambda: [candle(-4 * 1440 + i) for i in range(375) if complete or i != 20]
    )
    current = [dict(time=monday.isoformat(), open=25000, high=25001, low=24999, close=25000)]
    monkeypatch.setattr(
        charts, "live", lambda now: dict(date=str(monday.date()), status="live", signals=[], candles=current)
    )
    for _ in range(2):
        data = c.post("/api/ma-gap/nifty/live", json={}).json()
        assert data["candles"] == current and not data["signals"]
        assert not data["mix"]["comparable"]
        if complete:
            assert len(data["prior_candles"]) == 375
            assert data["prior_candles"][0]["time"] == friday.isoformat()
        else:
            assert data["prior_candles"] == [] and data["prior_issue"]
    assert len(calls) == 1


def test_bitcoin_replay_cache(client, monkeypatch):
    c, app = client
    monkeypatch.setattr(bitcoin, "now_ist", lambda: btc.START + 2 * DAY)
    for i in (-3, -2, -1, 0):
        app.state.store.put(
            "btc_futures_5m",
            str(btc.SAT + i * DAY),
            [b.model_dump(mode="json") for b in btc.session(btc.START + i * DAY, prior=i < 0)],
        )
    url = "/api/ma-gap/bitcoin/backtest"

    def replay():
        return c.post(url, json=dict(start=str(btc.SAT), end=str(btc.SAT))).json()

    data = replay()
    mix = data["sessions"][0]["mix"]
    assert len(mix["points"]) == 288 and mix["minutes"] == 5
    assert mix["selected"]["trades"][0]["entry_time"] == (btc.START + 25 * M).isoformat()
    assert data["comparison"]["included"] == 1
    assert len(app.state.store.list("ma_mix_signals")) == 1


def test_gas_cached_per_expiry_and_security(client, monkeypatch):
    c, app = client
    monkeypatch.setattr(gas_api, "now_ist", lambda: gas.END)
    monkeypatch.setattr(gas_api, "load_contract", lambda d: gas.CONTRACT)
    feed = gas.Feed([b for n in (3, 4, 5, 6) for b in gas.session(gas.DAY - n * DAY, setup=n == 3)])
    app.state.gas.broker = lambda: feed
    day = str(gas.FRIDAY)
    data = c.post("/api/ma-gap/natural-gas/backtest", json=dict(start=day, end=day)).json()
    assert data["sessions"][0]["mix"]["warmup"] == 500
    assert data["comparison"]["included"] == 1
    fresh = gas_api.GasAnalysis(app.state.store, lambda: gas.Feed([]))
    assert gas.FRIDAY in fresh.read(gas.CONTRACT, gas.FRIDAY, gas.FRIDAY, gas.END)
    assert not fresh.read(dict(gas.CONTRACT, security_id="1"), gas.FRIDAY, gas.FRIDAY, gas.END)


def test_missing_history_cannot_generate_signals_or_retry_every_poll(client, monkeypatch):
    c, app = client
    rows = [bar(i) for i in range(5)]
    chart = dict(
        date=str(OPEN.date()),
        status="live",
        signals=[dict(direction="bullish", known_at=stamp(4), stop=95)],
        candles=[
            dict(time=b.timestamp.isoformat(), open=b.open, close=b.close, low=b.low, high=b.high)
            for b in rows
        ],
    )
    monkeypatch.setattr(app.state.signal_charts, "live", lambda now: chart.copy())
    calls = []

    def unavailable(*args):
        calls.append(True)
        raise ValueError("Missing warm-up history")

    monkeypatch.setattr(Research, "nifty_prior", unavailable)
    for _ in range(2):
        data = c.post("/api/ma-gap/nifty/live", json={}).json()
        assert data["signals"] == chart["signals"]
        assert "Missing warm-up" in data["mix"]["issue"]
        assert data["mix"]["selected"] is None
    assert len(calls) == 1


@pytest.mark.parametrize("d", [1, -1])
def test_trailing_waits_for_indicator_close_then_exits_at_next_open(d):
    rows = [bar(i) for i in range(10)]
    points = [point(3, d), point(6, d), point(9, -d)]
    rows[5] = bar(5, h=104, l=96)
    points[2]["close"] = 100 - 6 * d
    s = GapSettings(exits="hybrid", reward=2)

    def replay(n):
        return run_mode(rows[:n], True, points, None, base(4, d), s, "existing", False)["trades"][0]

    assert not replay(8).get("exit_next")
    assert replay(9)["exit_next"]
    assert replay(10)["reason"] == "TSL"
    assert replay(10)["exit_time"] == stamp(9)


def test_partial_gas_history_is_not_silently_skipped(client, monkeypatch):
    c, app = client
    monkeypatch.setattr(gas_api, "now_ist", lambda: gas.END)
    monkeypatch.setattr(gas_api, "load_contract", lambda d: gas.CONTRACT)
    rows = [b for n in (3, 4, 5, 6, 7) for b in gas.session(gas.DAY - n * DAY, setup=n == 3)]
    app.state.gas.broker = lambda: gas.Feed([b for b in rows if b != rows[390]])
    day = str(gas.FRIDAY)
    data = c.post("/api/ma-gap/natural-gas/backtest", json=dict(start=day, end=day)).json()
    assert "Incomplete Natural Gas warm-up" in data["sessions"][0]["mix"]["issue"]
    assert data["comparison"]["excluded"] == 1


def test_prior_nifty_overlay_matches_standalone_without_counting_it(client):
    c, app = client
    charts = app.state.signal_charts
    for offset in (-4, -1, 0, 1, 2, 3):
        d = (OPEN + offset * DAY).date()

        def candles():
            return [
                candle(offset * 1440 + i, c=25005 if offset == 2 and i < 40 else 24998) for i in range(375)
            ]

        charts.data.chunk(f"v1:NIFTY:minute:{d}:{d}", candles)
    prev = str((OPEN + 2 * DAY).date())
    today = str((OPEN + 3 * DAY).date())
    result = dict(
        sessions=[
            dict(date=prev, trades=[], status="complete", chart_signal=signal(4 + 2 * 1440)),
            dict(date=today, trades=[], status="skipped", chart_signal=dict(stage="waiting")),
        ]
    )
    app.state.store.put("nifty_buy_result", "range", result)

    def replay(day):
        return c.post("/api/ma-gap/nifty/backtest", json=dict(run="range", day=day)).json()

    single = replay(prev)
    report = replay(today)
    assert len(single["signals"]) and single["signals"] == report["prior_signals"]
    assert not report["signals"] and not report["mix"]["closed"]["existing"]
    assert report["mix"]["prior_verified"]
    assert report["mix"]["history"] == single["mix"]["points"]
    assert any(p["cross"] for p in report["mix"]["history"])
    assert report["comparison"]["included"] == 1


@pytest.mark.parametrize("short", [True, False])
def test_prior_bitcoin_uses_its_own_reference_session(client, monkeypatch, short):
    c, app = client
    monkeypatch.setattr(bitcoin, "now_ist", lambda: btc.START + 2 * DAY)
    for i in (-4, -3, -2, -1, 0):
        rows = btc.session(btc.START + i * DAY, short=short, prior=i < -1)
        app.state.store.put(
            "btc_futures_5m", str(btc.SAT + i * DAY), [b.model_dump(mode="json") for b in rows]
        )

    def replay(day):
        d = str(day)
        return c.post("/api/ma-gap/bitcoin/backtest", json=dict(start=d, end=d)).json()["sessions"][0]

    today = replay(btc.SAT)
    prior = replay(btc.SAT - DAY)
    first = today["prior_signals"][0]
    assert first["direction"] == ("bearish" if short else "bullish")
    assert first["time"] == prior["entries"][0]["time"]
    assert first["known_at"] == prior["entries"][0]["known_at"]
    assert today["mix"]["history"] == prior["mix"]["points"]
    assert len(today["prior_candles"]) == 288
    assert len(today["mix"]["history"]) == 288


def test_prior_gas_includes_morning_entry_same_expiry(client, monkeypatch):
    c, app = client
    monkeypatch.setattr(gas_api, "now_ist", lambda: gas.END)
    monkeypatch.setattr(gas_api, "load_contract", lambda d: gas.CONTRACT)
    app.state.gas.broker = lambda: gas.Feed(
        [b for n in (3, 4, 5, 6, 7, 10) for b in gas.session(gas.DAY - n * DAY, setup=n == 4)]
    )
    d = str(gas.FRIDAY)
    report = c.post("/api/ma-gap/natural-gas/backtest", json=dict(start=d, end=d)).json()
    session = report["sessions"][0]
    assert len(session["prior_candles"]) == 179
    assert session["prior_signals"][0]["time"] == (gas.START - 4 * DAY + 15 * M).isoformat()
    assert len(session["mix"]["history"]) == 179
    assert report["signals"] == 0 and report["comparison"]["included"] == 1
