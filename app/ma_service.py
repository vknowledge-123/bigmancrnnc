"""Authenticated signal research. No orders, account settings or execution state changes."""

from collections import OrderedDict
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from threading import RLock
from time import monotonic
from typing import Literal

from fastapi import Depends, HTTPException
import httpx

from . import bitcoin, gas_api, chart_context
from .dhan import MarketRateLimit
from .ma_gap import GapSettings, Market, Mix, MODES, VERSION, indicator_bars
from .ma_replay import compare, liquidity, run_mode
from .models import Model, Bar, now_ist, IST

DAY = timedelta(days=1)


class Request(Model):
    run: str | None = None
    day: date | None = None
    start: date | None = None
    end: date | None = None
    rules: bitcoin.Rules = bitcoin.Rules()


def fingerprint(value):
    return sha256(repr(value).encode()).hexdigest()


def signature(rows):
    return tuple((b.timestamp, b.open, b.high, b.low, b.close) for b in rows)


def nifty_candles(session):
    return [
        Bar(timestamp=b["time"], open=b["open"], high=b["high"], low=b["low"], close=b["close"])
        for b in session["candles"]
    ]


class Research:
    def __init__(self, app, store):
        self.app = app
        self.store = store
        self.locks = {k: RLock() for k in ("nifty", "natural-gas", "bitcoin")}
        self.active = {}
        self.nifty_context = OrderedDict()
        self.context_retry = None
        self.overlays = {market: OrderedDict() for market in self.locks}
        self.failures = {}
        self.history = {market: OrderedDict() for market in self.locks}

    def nifty_prior(self, day, required, dataset=None):
        charts = self.app.state.signal_charts
        # Daily observations identify actual trading days, including holidays.
        start = day - 21 * DAY
        with self.store.db() as db:
            coverage = [
                (key.split(":")[3], key.split(":")[4])
                for (key,) in db.execute(
                    "SELECT request_key FROM stock_chunks WHERE request_key LIKE 'v1:NIFTY:daily:%'"
                )
            ]
            dates = {
                date.fromisoformat(r[0][:10])
                for r in db.execute(
                    """SELECT DISTINCT stamp FROM stock_bars JOIN stock_chunks ON chunk=id
                   WHERE request_key LIKE 'v1:NIFTY:daily:%' AND stamp>=? AND stamp<?""",
                    (str(start), str(day)),
                )
            }
        local = {}
        if dataset:
            for b in dataset.get("spot", []):
                stamp = date.fromisoformat(b["timestamp"][:10])
                if start <= stamp < day:
                    local.setdefault(stamp, []).append(Bar.model_validate(b))
            dates.update(
                date.fromisoformat(b["timestamp"][:10])
                for b in dataset.get("daily", [])
                if str(start) <= b["timestamp"][:10] < str(day)
            )
        with self.store.db() as db:
            refs = {
                key.split(":")[3]: ref
                for key, ref in db.execute(
                    "SELECT request_key,id FROM stock_chunks WHERE request_key LIKE 'v1:NIFTY:minute:%'"
                )
                if key.split(":")[3] == key.split(":")[4]
            }
        dates.update(date.fromisoformat(k) for k in refs if str(start) <= k < str(day))
        # The live scanner may already hold the previous session before the
        # permanent minute cache has been populated.
        reference = charts.reference
        if dataset is None and reference and reference[0][0] == day and reference[2]:
            prior = reference[2]
            d = prior[0].timestamp.date()
            if start <= d < day and len(prior) == 375:
                local[d] = prior
        dates.update(local)
        # If there are unaccounted weekdays after the most recent dated cache, refresh
        # the calendar once. Never interpret a missing minute download as a holiday.
        recent = sorted(dates, reverse=True)[: (required + 124) // 125]
        earliest = min(recent, default=start)
        unknown = [earliest + i * DAY for i in range(1, (day - earliest).days)]
        gaps = [
            d
            for d in unknown
            if d.weekday() < 5 and d not in dates and not any(a <= str(d) <= b for a, b in coverage)
        ]
        if len(recent) * 125 < required or gaps:
            try:
                ref = charts.data.chunk(
                    f"v1:NIFTY:daily:{start}:{day - DAY}", lambda: charts.broker().daily(start, day)
                )
                dates.update(b.timestamp.date() for b in charts.data.read(ref) if b.timestamp.date() < day)
            except (ValueError, RuntimeError, httpx.HTTPError, HTTPException):
                # A known previous session is still useful if older MA history
                # cannot be fetched. Never bridge an unverified missing weekday.
                if gaps:
                    dates = {d for d in dates if d > max(gaps)}
                if not dates:
                    raise
        result = []
        for d in sorted(dates, reverse=True):
            stamp = str(d)
            if d in local:
                rows = sorted(local[d], key=lambda b: b.timestamp)
            else:
                key = f"v1:NIFTY:minute:{d}:{d}"
                ref = refs.get(stamp) or charts.data.chunk(key, lambda: charts.broker().spot_history(d))
                rows = charts.data.read(ref, d)
            # This chart follows regular sessions only. Skip short weekend
            # sessions and reach further back, never patch a weekday data gap.
            if d.weekday() >= 5 and len(rows) != 375:
                continue
            if len(rows) != 375:
                raise ValueError(f"Incomplete or special Nifty session {d}. Expected 375 regular minutes.")
            aggregated = indicator_bars(rows, True)
            if not result:
                context_key = (str(day), (dataset or {}).get("id"))
                self.nifty_context[context_key] = [
                    dict(time=b.timestamp.isoformat(), open=b.open, high=b.high, low=b.low, close=b.close)
                    for b in rows
                ]
                self.nifty_context.move_to_end(context_key)
                if len(self.nifty_context) > 48:
                    self.nifty_context.popitem(last=False)
            result = aggregated + result
            if len(result) >= required:
                break
        return result[-required:]

    def prior(self, market, day, contract, s, dataset):
        n = s.warmup()
        key = (market, str(day), contract, n, (dataset or {}).get("id"))
        history = self.history[market]
        if key in history:
            history.move_to_end(key)
            return history[key]
        if market == "nifty":
            rows = self.nifty_prior(day, n, dataset)
        elif market == "bitcoin":
            sessions = self.app.state.bitcoin.history(day - 2 * DAY, day - DAY)
            rows = [b for d in sorted(sessions) for b in sessions[d]]
            if len(rows) != 576:
                raise ValueError("Two complete Bitcoin sessions are required")
        else:
            gas = self.app.state.gas
            with gas.lock:
                if gas.history.get("key") != contract:
                    raise ValueError("Contract changed. Refresh Natural Gas.")
                days = gas.history["days"]
                partial = gas.history.get("partial", set())
                rows = []
                for d in sorted((t for t in days.keys() | partial if t < day), reverse=True):
                    if d in partial:
                        raise ValueError(f"Incomplete Natural Gas warm-up session {d}")
                    rows = days[d] + rows
                    if len(rows) >= n:
                        break
        if len(rows) < n:
            raise ValueError(f"Only {len(rows)} of {n} required prior candles available for this contract")
        history[key] = rows[-n:]
        if len(history) > 48:
            history.popitem(last=False)
        return history[key]

    def calculate(self, market, contract, day, s, warm, bars, live):
        minutes = 3 if market == "nifty" else 5
        params = s.model_dump(
            include={
                "source",
                "ema1",
                "ema2",
                "sma",
                "price",
                "fast1",
                "slow1",
                "fast2",
                "slow2",
                "fast3",
                "slow3",
                "length",
                "atr",
                "moves",
            }
        )
        key = fingerprint((VERSION, market, contract, day, minutes, params, signature(warm)))
        stamps = signature(bars)
        digest = fingerprint(stamps)
        current = self.active.get(market) if live else None
        if current and key == current["key"] and stamps[: len(current["stamps"])] == current["stamps"]:
            calc = current["calc"]
            points = current["points"]
            previous = current["previous"]
            if stamps == current["stamps"]:
                return previous, list(points)
        else:
            if not live:
                saved = self.store.get("ma_mix_bars", key)
                if saved and saved["digest"] == digest:
                    return saved["previous"], saved["points"]
            calc = Mix(s, minutes)
            prior_points = []
            for b in warm:
                previous = calc.update(b)
                if previous:
                    prior_points.append(previous)
            previous = {**previous, "history": prior_points[-125:] if minutes == 3 else prior_points[-288:]}
            points = []
        for bar in bars[len(points) :]:
            points.append(calc.update(bar))
        if live:
            self.active[market] = dict(key=key, calc=calc, stamps=stamps, points=points, previous=previous)
        self.store.put(
            "ma_mix_bars",
            key,
            dict(
                version=VERSION,
                market=market,
                day=str(day),
                params=params,
                contract=contract,
                digest=digest,
                previous=previous,
                points=points,
            ),
        )
        return previous, list(points)

    def enrich(self, session, market, contract, s, live, dataset=None):
        nifty = market == "nifty"
        day = date.fromisoformat(session["date"]) if nifty else session["date"]
        rows = nifty_candles(session) if nifty else session["candles"]
        state = dict(
            minutes=3 if nifty else 5,
            warmup=0,
            required=s.warmup(),
            points=[],
            comparable=False,
            selected=None,
            closed={},
            mode=s.mode,
        )
        session["mix"] = state
        if (
            not rows
            or session.get("stage") in ("weekend", "incomplete", "no_data")
            or session.get("chart_issue")
        ):
            state["issue"] = session.get("chart_issue") or session.get("reason") or "No complete session"
            return
        if nifty and (session.get("missing") or session.get("status") == "delayed"):
            state["issue"] = "Missing Nifty minutes. Waiting for a continuous series."
            return
        end = datetime.combine(day, time(15, 30), IST) if nifty else session["closing"]
        finished = rows[-1].timestamp + timedelta(minutes=1 if nifty else 5) == end
        if not live and not finished:
            state["issue"] = "Incomplete session. Excluded from comparison."
            return
        previous_error = self.failures.get(market)
        if (
            live
            and previous_error
            and previous_error[0] == (contract, day)
            and monotonic() < previous_error[1]
        ):
            state["history_unavailable"] = True
            state["issue"] = previous_error[2]
            return
        try:
            bars = indicator_bars(rows, nifty)
            warm = self.prior(market, day, contract, s, dataset)
            previous, points = self.calculate(market, contract, day, s, warm, bars, live)
        except (ValueError, RuntimeError, httpx.HTTPError, HTTPException) as exc:
            state["history_unavailable"] = True
            state["issue"] = "MA Gap unavailable. " + (
                str(exc) if isinstance(exc, ValueError) else "Check historical data access or retry later."
            )
            if live:
                delay = max(30, exc.retry_after) if isinstance(exc, MarketRateLimit) else 30
                self.failures[market] = ((contract, day), monotonic() + delay, state["issue"])
            return
        if live:
            self.failures.pop(market, None)
        state.update(
            warmup=len(warm),
            points=points,
            comparable=finished,
            prior=previous["blend"],
            history=previous.get("history", []),
        )
        first = liquidity(session, nifty)
        for mode in MODES:
            replay = run_mode(rows, nifty, points, previous, first, s, mode, finished)
            state["closed"][mode] = [t["net"] for t in replay["trades"] if t["net"] is not None]
            if mode == s.mode:
                state["selected"] = replay
        scan_key = fingerprint((VERSION, market, contract, day, first, s.model_dump_json()))
        record = dict(
            version=VERSION,
            day=str(day),
            market=market,
            contract=list(contract) if isinstance(contract, tuple) else contract,
            settings=s.model_dump(),
            through=rows[-1].timestamp.isoformat(),
            selected=state["selected"],
            closed=state["closed"],
        )
        if self.store.get("ma_mix_signals", scan_key) != record:
            self.store.put("ma_mix_signals", scan_key, record)

    def overlay(self, session, market, contract, settings, request, dataset, result, earlier):
        """Decorate the previous session without adding it to today's replay."""
        prior = session.get("prior_candles")
        session["prior_signals"] = []
        if not prior:
            return
        nifty = market == "nifty"
        rows = nifty_candles({"candles": prior}) if nifty else prior
        day = rows[0].timestamp.date()
        mix = session["mix"]
        issues = []
        source = earlier.get(day)
        if source and signature(source["candles"]) != signature(rows):
            source = None
        charts = self.app.state.signal_charts
        if nifty:
            profile = request.run or charts.config().model_dump_json()
        else:
            profile = request.rules.model_dump_json()
        key = fingerprint(
            (
                market,
                contract,
                day,
                signature(rows),
                profile,
                settings.model_dump_json(),
                bool(mix.get("history_unavailable")),
            )
        )
        overlays = self.overlays[market]
        cached = overlays.get(key)
        if cached and monotonic() < cached[0] and not (source and cached[3]):
            overlays.move_to_end(key)
            _, signals, points, issues = cached
        else:
            signals, points = [], []
            retry = 300
            try:
                if source:
                    record = source
                elif nifty:
                    record = chart_context.nifty_record(
                        charts, day, rows, result, dataset, cached_only=mix.get("history_unavailable", False)
                    )
                else:
                    record = chart_context.futures_record(
                        self.app, market, day, contract, rows, request.rules
                    )
                signals = chart_context.entries(record, nifty)
            except (ValueError, RuntimeError, httpx.HTTPError, HTTPException) as exc:
                issues.append("Previous setup signals unavailable. Check earlier reference history.")
                if isinstance(exc, MarketRateLimit):
                    retry = max(retry, exc.retry_after)
            # Use exactly the seed that a replay of the previous date uses.
            # Only that day's candles may produce its crosses.
            try:
                if source and source["mix"]["comparable"]:
                    points = source["mix"]["points"]
                elif not mix.get("history_unavailable"):
                    warm = self.prior(market, day, contract, settings, dataset)
                    _, points = self.calculate(
                        market, contract, day, settings, warm, indicator_bars(rows, nifty), False
                    )
            except (ValueError, RuntimeError, httpx.HTTPError, HTTPException) as exc:
                if isinstance(exc, MarketRateLimit):
                    retry = max(retry, exc.retry_after)
            if not points:
                issues.append("Previous indicator signals unavailable. More warm-up history is required.")
            overlays[key] = (monotonic() + (retry if issues else 86400), signals, points, issues)
            if len(overlays) > 64:
                overlays.popitem(last=False)
        session["prior_signals"] = signals
        mix["prior_verified"] = bool(points)
        if points:
            mix["history"] = points
        if issues:
            session["prior_issue"] = " ".join(issues)

    def run(self, market, kind, request):
        live = kind == "live"
        s = GapSettings.model_validate(self.store.get("ma_mix_settings", market, {}))
        dataset = None
        result = {}
        if market == "nifty":
            charts = self.app.state.signal_charts
            contract = "NIFTY:13"
            if live:
                data = charts.live(now_ist())
                sessions = [data]
            else:
                if not request.run:
                    raise ValueError("Select a saved Nifty backtest")
                result = self.store.get("nifty_buy_result", request.run)
                if not result:
                    raise HTTPException(404, "Backtest unavailable")
                if result.get("dataset_id"):
                    dataset = self.store.get("dataset", result["dataset_id"])
                    if dataset is not None:
                        dataset["id"] = result["dataset_id"]
                if kind == "compare":
                    sessions = []
                    for record in sorted(result["sessions"], key=lambda r: r["date"]):
                        d = date.fromisoformat(record["date"])
                        if request.start and d < request.start or request.end and d > request.end:
                            continue
                        row = charts.history(request.run, d, result)
                        self.enrich(row, market, contract, s, False, dataset)
                        sessions.append(
                            dict(mix=dict(comparable=row["mix"]["comparable"], closed=row["mix"]["closed"]))
                        )
                    return dict(comparison=compare(sessions))
                data = charts.history(request.run, request.day, result)
                sessions = [data]
        else:
            if not live and (not request.start or not request.end):
                raise ValueError("Select the replay dates")
            if market == "bitcoin":
                btc = self.app.state.bitcoin
                data = (
                    btc.live(request.rules)
                    if live
                    else btc.replay(
                        bitcoin.Replay(**request.rules.model_dump(), start=request.start, end=request.end)
                    )
                )
                contract = bitcoin.PAIR
            else:
                gas = self.app.state.gas
                data = (
                    gas.live() if live else gas.replay(gas_api.GasRange(start=request.start, end=request.end))
                )
                c = data["contract"]
                contract = (c["symbol"], c["expiry"], c["security_id"])
            if live:
                # Gas live responses may be shared by other chart tabs.
                data = dict(data, session=dict(data["session"]))
                sessions = [data["session"]]
            else:
                sessions = data["sessions"]
        for session in sessions:
            self.enrich(session, market, contract, s, live, dataset)
        if market == "nifty":
            # Context is display-only. The selected session is the sole input
            # to liquidity entries, stop/target checks and the simulation.
            key = (data["date"], (dataset or {}).get("id"))
            retry = self.context_retry
            if (
                key not in self.nifty_context
                and not data["mix"].get("history_unavailable")
                and not (live and retry and retry[0] == key and monotonic() < retry[1])
            ):
                # A delayed or incomplete chart can still display its prior
                # session even if the usual indicator calculation was skipped.
                try:
                    self.nifty_prior(date.fromisoformat(data["date"]), 125, dataset)
                except (ValueError, RuntimeError, httpx.HTTPError, HTTPException) as exc:
                    if live:
                        delay = max(30, exc.retry_after) if isinstance(exc, MarketRateLimit) else 30
                        self.context_retry = (key, monotonic() + delay)
            data["prior_candles"] = self.nifty_context.get(key, [])
            if not data["prior_candles"]:
                data["prior_issue"] = (
                    "Previous regular session unavailable. Showing the selected session only."
                )
        earlier = {}
        for session in sessions:
            self.overlay(session, market, contract, s, request, dataset, result, earlier)
            if market != "nifty":
                earlier[session["date"]] = session
        if not live:
            data["comparison"] = compare(sessions)
        data["mix_settings"] = s.model_dump()
        return data


def register_ma_gap(app, store, require):
    service = Research(app, store)
    auth = [Depends(require)]

    @app.get("/api/ma-gap/{market}/settings", dependencies=auth)
    def settings(market: Market):
        return GapSettings.model_validate(store.get("ma_mix_settings", market, {}))

    @app.post("/api/ma-gap/{market}/settings", dependencies=auth)
    def save(market: Market, settings: GapSettings):
        store.put("ma_mix_settings", market, settings.model_dump())
        return settings

    @app.post("/api/ma-gap/{market}/{kind}", dependencies=auth)
    def calculate(market: Market, kind: Literal["live", "backtest", "compare"], request: Request):
        try:
            with service.locks[market]:
                return service.run(market, kind, request)
        except MarketRateLimit as exc:
            raise HTTPException(429, str(exc), headers={"Retry-After": str(exc.retry_after)}) from None
