"""Previous-session entries for the chart only. No orders or comparison trades."""

from datetime import datetime, time, timedelta

from . import bitcoin, gas_signals
from .models import Bar, IST
from .nifty_buy import BuySettings, spot_chart_signal
from .nifty_bias import index_bias
from .nifty_futures import daily_series
from .nifty_reconciliation import reconcile
from .nifty_signals import chart, closed_index
from .strategy import previous_candle

DAY = timedelta(days=1)


def nifty_record(charts, day, rows, result, dataset, *, cached_only=False):
    until = datetime.combine(day, time(15, 30), IST)
    index = closed_index(rows, day, until)
    saved = next((r for r in result.get("sessions", []) if r["date"] == str(day)), None)
    if (
        saved
        and not saved.get("chart_issue")
        and ("chart_signal" in saved or saved.get("signal") or saved.get("trades") or saved.get("attempts"))
    ):
        return chart(day, index, until, saved, "Backtest", "")

    # A one-day backtest or a live preview may have no stored record for
    # yesterday. Rebuild its setup with the same scanner, isolated from today.
    def broker():
        if cached_only:
            raise ValueError("Earlier history unavailable during broker cooldown")
        return charts.broker()

    settings = BuySettings.model_validate(result["settings"]) if result.get("settings") else charts.config()
    start = day - 20 * DAY
    daily = [
        Bar.model_validate(b)
        for b in (dataset or {}).get("daily", [])
        if str(start) <= b["timestamp"][:10] < str(day)
    ]
    if not daily:
        with charts.store.db() as db:
            refs = [
                (key.split(":")[3:5], ref)
                for key, ref in db.execute(
                    "SELECT request_key,id FROM stock_chunks WHERE request_key LIKE 'v1:NIFTY:daily:%'"
                )
            ]
        ref = next((ref for (a, z), ref in refs if a <= str(day - 15 * DAY) and z >= str(day - DAY)), None)
        if not ref:
            ref = charts.data.chunk(f"v1:NIFTY:daily:{start}:{day - DAY}", lambda: broker().daily(start, day))
        daily = [b for b in charts.data.read(ref) if start <= b.timestamp.date() < day]
    previous = previous_candle(daily, day).timestamp.date()
    minutes = [
        Bar.model_validate(b) for b in (dataset or {}).get("spot", []) if b["timestamp"][:10] == str(previous)
    ]
    if not minutes:
        ref = charts.data.chunk(
            f"v1:NIFTY:minute:{previous}:{previous}", lambda: broker().spot_history(previous)
        )
        minutes = charts.data.read(ref, previous)
    daily, audit = reconcile(
        daily, day, minutes, charts.store, intraday_gap=result.get("use_intraday_gap_range", False)
    )
    bias = index_bias(daily, day, settings, lambda dates: daily_series(charts.store, broker, dates))
    _, setup = spot_chart_signal(
        rows, daily, day, settings, until, minutes, bias, gap_range=audit.get("gap_range")
    )
    return chart(day, index, until, dict(chart_signal=setup, daily_bias=bias), "Prior session", "")


def futures_record(app, market, day, contract, rows, rules):
    if market == "bitcoin":
        previous = app.state.bitcoin.history(day - DAY, day - DAY)[day - DAY]
        return bitcoin.analyse(day, previous, rows, bitcoin.opening(day) + DAY, rules)
    gas = app.state.gas
    with gas.lock:
        if gas.history.get("key") != contract:
            raise ValueError("Natural Gas contract changed")
        days = gas.history["days"]
        partial = gas.history.get("partial", set())
        prior = max((d for d in days.keys() | partial if d < day), default=None)
        if not prior or prior in partial:
            raise ValueError("Previous Natural Gas reference missing")
        return gas_signals.analyse(day, {prior: days[prior], day: rows}, gas_signals.session_hours(day)[1])


def entries(record, nifty):
    if record.get("stage") in ("incomplete", "no_data") or record.get("chart_issue"):
        raise ValueError("Missing previous setup data")
    if nifty:
        return record.get("signals", [])
    direction = "bullish" if record.get("bias") == "long" else "bearish"
    return [
        dict(
            time=m["time"].isoformat(),
            known_at=m["known_at"].isoformat(),
            price=m["price"],
            stop=m["stop"],
            direction=direction,
            number=i,
            setup_label="Swing sweep",
        )
        for i, m in enumerate(record.get("entries", []), 1)
    ]
