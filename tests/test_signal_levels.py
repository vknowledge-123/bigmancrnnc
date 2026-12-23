from datetime import timedelta

import pytest

from app.nifty_buy import BuyControls, snapshot, spot_chart_signal
from app.nifty_buy_risk import MINUTE
from app.nifty_signals import chart
from app.stock_models import stock_defaults
from test_opening_stock_signals import bars, daily, OPEN
from test_stock_setup_toggles import scan
import test_bitcoin as btc
import test_natural_gas as gas


@pytest.mark.parametrize("first", [(77, 80, 76, 79), (79, 80, 76, 77), (78, 78, 78, 78)])
def test_gap_down_latest_green_strict_and_no_zone(first):
    rows = bars([first, (70, 75, 65, 72), (73, 74, 64, 65), (65, 67, 61, 62)])
    key = ["gap_retracement_bearish"]
    assert scan(rows[:-1], True, key)[0] is None
    at, a = scan(rows, True, key)
    assert at == OPEN + 4 * MINUTE and a["confirmation_level"] == 65
    assert not a["retracement_required"]
    assert scan(rows, False, key)[0] is None
    rows[0].high = 90
    assert scan(rows, True, key)[0] is None


def test_early_pdl_break_late_confirmation_after_opposite_1015_breakout():
    # PDL 90, PDH 110. First break on 09:24, bullish breakout on 10:15.
    prices = [(95, 98, 91, 96)] * 9 + [(96, 97, 89, 90)] + [(96, 97, 91, 96)] * 50
    prices.extend([(96, 102, 91, 101), (101, 102, 88, 89)])
    key = ["early_low_breakdown"]
    rows = bars(prices)
    assert scan(rows[:10], True, key)[0] is None
    at, a = scan(rows, True, key)
    assert at == OPEN + 62 * MINUTE and not a["direction_event"]
    assert a["sweep_candle"] == rows[9].timestamp.isoformat() and a["confirmation_level"] == 91
    assert scan(rows, False, key)[0] is None
    assert scan(rows, True, [])[0] is None
    rows[0].open = 90
    rows[0].low = 90
    assert scan(rows, True, key)[0] is None
    rows = bars(prices)
    rows[9].low = 90
    rows[10].low = 89
    assert scan(rows, True, key)[0] is None


def test_chart_includes_last_minute_even_after_trading_cutoff():
    s = snapshot(stock_defaults("nifty50"), BuyControls())
    s.entry_setups = ["early_low_breakdown"]
    prices = [(95, 98, 89, 96)] + [(96, 97, 91, 96)] * 373 + [(96, 97, 86, 88)]
    rows = bars(prices)
    close = OPEN + 375 * MINUTE
    args = rows, daily(True), OPEN.date(), s
    assert spot_chart_signal(*args, close - timedelta(seconds=1), None, None)[0] is None
    at, a = spot_chart_signal(*args, close, None, None)
    assert at == close and a["entry_setup"] == "early_low_breakdown"
    assert s.nifty.exit_time != "15:31"


def plot(values, short=False, key="sweep_bullish", known=3):
    rows = bars(values, short)
    for row in rows:
        for attr in ("open", "high", "low", "close"):
            setattr(row, attr, 24900 + getattr(row, attr))
    audit = dict(
        entry_setup=key,
        signal_time=(OPEN + known * MINUTE).isoformat(),
        stage="confirmed",
        bias="bearish" if short else "bullish",
        sweep_candle=OPEN.isoformat(),
        retest_candle=(OPEN + MINUTE).isoformat(),
    )
    return chart(
        OPEN.date(),
        {b.timestamp: b for b in rows},
        rows[-1].timestamp + MINUTE,
        dict(signal=audit),
        "Backtest",
        "",
    )["signals"]


@pytest.mark.parametrize("short", [False, True])
def test_trail_only_after_target_complete_buckets_and_strict_latest_reference(short):
    values = [
        (90, 93, 85, 92),
        (92, 96, 91, 95),
        (95, 101, 94, 100),
        (100, 140, 96, 130),
        (130, 161, 129, 160),
        (160, 165, 140, 158),
        (158, 160, 100, 120),
        (120, 125, 97, 110),
        (110, 116, 94, 96),
        (96, 110, 95, 99),
        (99, 101, 94, 98),
        (98, 100, 90, 93),
    ]
    (before,) = plot(values[:4], short)
    assert before["phase"] == "open" and not before["events"]
    (active,) = plot(values[:-1], short)
    assert active["phase"] == "trailing"
    assert active["trail"][-1]["price"] == 24900 + (104 if short else 96)
    assert active["target"] == 24900 + (40 if short else 160)
    (mark,) = plot(values, short)
    assert [e["event"] for e in mark["events"]] == ["TG", "TSL"]
    assert mark["events"][-1]["known_at"] == (OPEN + 12 * MINUTE).isoformat()
    assert mark["events"][-1]["close"] == 24900 + (107 if short else 93)
    assert mark["stop"] == 24900 + (109 if short else 91)


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize(
    "key",
    [
        "gap_second_bullish",
        "gap_retracement_bearish",
        "gap_anchor_bearish",
        "early_low_breakdown",
        "early_high_rejection",
        "early_low_rejection",
    ],
)
def test_frozen_day_stop_then_fresh_pair_only_and_no_third_signal(short, key):
    prices = [
        (90, 93, 85, 92),
        (92, 96, 91, 95),
        (95, 101, 94, 100),
        (100, 105, 88, 92),
        (92, 108, 90, 107),
        (107, 164, 85, 92),
        (92, 110, 88, 109),
        (109, 111, 84, 95),
        (95, 112, 87, 112),
        (112, 114, 80, 81),
        (81, 119, 81, 118),
    ]
    (a,) = plot(prices[:5], short, key)
    assert a["stop"] == 24900 + (115 if short else 85) and a["phase"] == "open"
    (a,) = plot(prices[:7], short, key)
    assert a["phase"] == "stopped" and a["events"][0]["event"] == "SL"
    first, second = plot(prices, short, key)
    assert second["direction"] == first["direction"] and second["number"] == 2
    assert second["known_at"] == (OPEN + 9 * MINUTE).isoformat()
    assert second["stop"] == 24900 + (116 if short else 84)
    assert second["phase"] == "stopped"


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("market", ["btc", "gas"])
def test_five_minute_stop_reentry_live_prefix_and_session_limit(market, short):
    if market == "btc":
        previous = btc.session(btc.START - btc.DAY, short, True)
        rows = btc.session(btc.START, short)

        def read(until):
            return btc.analyse(btc.SAT, previous, rows, until, btc.Rules())
    else:
        rows = gas.session(gas.DAY, short, True)
        days = {gas.DAY: rows, gas.FRIDAY: gas.session(gas.FRIDAY, short)}

        def read(until):
            return gas.analyse(gas.DAY, days, until)

    changes = [
        (101, 102, 93, 97),
        (97, 104, 96, 103),
        (103, 104, 91, 94),
        (94, 105, 92, 105),
        (105, 106, 90, 91),
        (91, 108, 90, 107),
    ]
    for row, (o, h, l, c) in zip(rows[-6:], changes):
        if short:
            o, h, l, c = 200 - o, 200 - l, 200 - h, 200 - c
        row.open, row.high, row.low, row.close = o, h, l, c
    live = read(rows[-2].timestamp - timedelta(seconds=1))
    assert len(live["entries"]) == 1
    assert live["entries"][0]["stop_at"] == rows[-5].timestamp
    result = read(rows[-1].timestamp + gas.STEP)
    first, second = result["entries"]
    assert first == live["entries"][0]
    assert second["known_at"] == rows[-2].timestamp
    assert second["stop"] == (109 if short else 91)
    assert [e["event"] for e in result["events"][-3:]] == ["stop", "second_signal", "second_stop"]


def test_chart_missing_minutes_never_infer_or_bypass_stop():
    rows = bars([(95, 98, 91, 96)] * 5)
    for b in rows:
        for attr in ("open", "high", "low", "close"):
            setattr(b, attr, getattr(b, attr) + 25000)
    missing = dict(
        chart_signal=dict(
            stage="confirmed",
            signal_time=rows[2].timestamp.isoformat(),
            bias="bullish",
            entry_setup="sweep_bullish",
        )
    )
    partial = {b.timestamp: b for i, b in enumerate(rows) if i != 1}
    assert not chart(OPEN.date(), partial, OPEN + 5 * MINUTE, missing, "Backtest", "")["signals"]
    missing["chart_signal"]["signal_time"] = rows[1].timestamp.isoformat()
    (a,) = chart(OPEN.date(), partial, OPEN + 5 * MINUTE, missing, "Backtest", "")["signals"]
    assert a["through"] == OPEN.isoformat() and not a["events"]


def test_live_armed_and_replay_share_pdl_signal_without_broker_read(tmp_path):
    from app.nifty_signals import SignalCharts
    from app.store import Store
    from types import SimpleNamespace

    store = Store(tmp_path)
    s = snapshot(stock_defaults("nifty50"), BuyControls())
    s.entry_setups = ["early_low_breakdown"]
    prices = [(95, 98, 89, 96)] + [(96, 97, 91, 96)] * 68 + [(96, 97, 86, 88)]
    rows = bars(prices)
    prior = daily(True)
    for b in rows + prior:
        for attr in ("open", "high", "low", "close"):
            setattr(b, attr, getattr(b, attr) + 25000)
    store.put(
        "stock_session",
        "active",
        dict(
            engine="nifty_buy",
            mode="paper",
            date=str(OPEN.date()),
            status="watching",
            settings=s.model_dump(mode="json"),
            daily_bias=dict(bias="bearish"),
            trades=[],
        ),
    )
    market = SimpleNamespace(nifty=rows, nifty_daily=prior)
    never = lambda: pytest.fail("Expected reuse of armed data")
    graphs = SignalCharts(store, None, never, never, SimpleNamespace(markets={"active": market}))
    now = OPEN + len(rows) * MINUTE
    assert not graphs.live(now - MINUTE)["signals"]
    (m,) = graphs.live(now)["signals"]
    assert m["setup"] == "early_low_breakdown" and m["stop"] == 25098 and m["target"] == 25028
    from app.models import Dataset
    from app.nifty_buy_backtest import run

    # The first option order is outside this window. The chart must still confirm.
    s.nifty.exit_time = "10:20"
    dataset = Dataset(name="Short session", source="dhan_rolling", spot=rows, daily=prior, options=[])
    r = run(dataset, s)["sessions"][0]
    assert not r["trades"] and r["chart_signal"]["entry_setup"] == "early_low_breakdown"
    assert chart(OPEN.date(), {b.timestamp: b for b in rows}, now, r, "Backtest", "")["signals"] == [m]
