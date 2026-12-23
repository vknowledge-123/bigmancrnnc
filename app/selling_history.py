"""Dated Nifty catalog + versioned OI history, separate from the legacy cache."""

from datetime import date, timedelta
from uuid import uuid4

from fastapi import Depends
from pydantic import model_validator

from .dhan import bars, BrokerError
from .history import download_history, validate_dataset
from .historical_stock_contracts import NiftyContractMaster
from .models import Dataset, HistoryRequest, Model, OptionBar, Settings, now_ist
from .nifty_futures import daily_series
from .selling_replay import replay_day, prior_minutes, report, LABELS, trial_settings
from .strategy import previous_candle


class Comparison(Model):
    start: date
    split: date
    end: date
    settings: Settings
    refresh: bool = False
    test_flexible_entry: bool = False

    @model_validator(mode="after")
    def valid_range(self):
        if not self.start <= self.split < self.end < now_ist().date() or (self.end - self.start).days > 365:
            raise ValueError(
                "Choose completed sessions with a development cutoff before the end, up to one year"
            )
        if self.settings.management_mode != "adaptive_oi":
            raise ValueError("Select and save Automatic Greeks + OI before comparing")
        return self


def minutes(data, broker, day, cancel):
    key = f"v1:NIFTY:minute:{day}:{day}"
    return data.read(data.chunk(key, lambda: broker().spot_history(day), cancel), day)


def load_history(data, broker, day, daily, cancel, progress, refresh=False, *, selected=None, spot_rows=None):
    prior = previous_candle(daily, day).timestamp.date()
    master = NiftyContractMaster(data.store, ["NIFTY"], cancel)
    if selected is None:
        expiry, contracts = master.nearest(day, prior)
        series = 1
    else:
        expiry = selected
        series, contracts = master.selected(day, prior, selected)
    lot = next(iter(contracts.values()))["lot_size"]
    key = f"v1:{day}:{expiry}:{lot}:" + master.summaries[-1]["sha256"]
    cached = None if refresh else data.store.get("selling_oi", key)
    if cached:
        return Dataset.model_validate(cached)
    spot = spot_rows or minutes(data, broker, day, cancel)
    refs = [b for b in daily if day - timedelta(days=15) <= b.timestamp.date() < day]
    if expiry < now_ist().date() and (series > 3 or (expiry - day).days > series * 7):
        raise ValueError(
            f"Cannot verify Dhan weekly series for {expiry}. Import exact-contract OI or choose nearest expiry."
        )
    client = broker()
    if expiry >= now_ist().date():
        # Subscribe at the open to a fixed range. Never pick the universe from future highs/lows.
        atm = round(min(spot, key=lambda b: b.timestamp).open / 50) * 50
        options = []
        universe = [(k, v) for k, v in contracts.items() if abs(k[0] - atm) <= 750]
        for i, ((strike, kind), contract) in enumerate(universe):
            if cancel():
                raise ValueError("Cancelled")
            progress(i, len(universe), f"{day} exact {strike} {kind}")
            resolved = client.resolve([dict(strike=strike, option_type=kind)], expiry)[0]
            if (
                str(resolved["security_id"]) != contract["exchange_contract_id"]
                or resolved["lot_size"] != lot
            ):
                raise ValueError("Dhan and dated NSE contract identifiers disagree")
            raw = client.call(
                "POST",
                "/charts/intraday",
                dict(
                    securityId=resolved["security_id"],
                    exchangeSegment="NSE_FNO",
                    instrument="OPTIDX",
                    interval="1",
                    oi=True,
                    fromDate=f"{day} 09:14:00",
                    toDate=f"{day} 15:30:00",
                ),
                "history",
            )
            candles = bars(raw)
            oi = raw.get("open_interest", raw.get("oi"))
            if not isinstance(oi, list) or len(oi) != len(candles):
                raise ValueError("Missing or misaligned option OI")
            for b, value in zip(candles, oi):
                if b.timestamp.date() == day and "09:15" <= b.timestamp.strftime("%H:%M") < "15:30":
                    options.append(
                        OptionBar(
                            **b.model_dump(),
                            strike=strike,
                            option_type=kind,
                            expiry=expiry,
                            lot_size=lot,
                            oi=value,
                        )
                    )
        result = validate_dataset(
            Dataset(name=f"Nifty OI {day}", source="dhan_fixed", daily=refs, spot=spot, options=options)
        )
    else:

        class CachedUnderlying:
            def spot_history(self, _):
                return spot

            def daily(self, *_):
                return refs

            def rolling(self, *args):
                return client.rolling(*args)

        req = HistoryRequest(
            session_date=day,
            expiry_date=expiry,
            historical_lot_size=lot,
            mapping_confirmed=True,
            expiry_code=series,
            strike_range=10 if series == 1 else 3,
        )
        result = download_history(CachedUnderlying(), req, progress, cancel)
        result.metadata["expiry_mapping"] = (
            f"NSE listed expiry {expiry} mapped to Dhan WEEK {series}. Dhan does not return absolute expiry."
        )
    if any((b.strike, b.option_type) not in contracts for b in result.options):
        raise ValueError("Returned strike outside the dated NSE catalog")
    if not any(b.oi is not None and b.oi > 0 for b in result.options):
        raise ValueError("Dhan returned no option OI")
    result.metadata.update(catalog=master.summaries[-1], expiry=str(expiry), lot_size=lot, series=series)
    if cancel():
        raise ValueError("Cancelled")
    data.store.put("selling_oi", key, result.model_dump(mode="json"))
    return result


def exact_oi(data, broker, day, expiry, history, options, cancel, progress):
    """Try dated security IDs beyond rolling coverage. Reject other series and conflicting prices."""
    catalog = NiftyContractMaster(data.store, ["NIFTY"], cancel)
    prior = date.fromisoformat(history.metadata["catalog"]["master_date"])
    _, contracts = catalog.selected(day, prior, expiry)
    digest = catalog.summaries[-1]["sha256"]
    if digest != history.metadata["catalog"]["sha256"]:
        raise ValueError("NSE catalog changed during OI recovery")
    groups = {}
    for bar in options:
        groups.setdefault((bar.strike, bar.option_type), {})[bar.timestamp] = bar
    recovered = {}
    for i, (key, prices) in enumerate(sorted(groups.items())):
        if cancel():
            raise ValueError("Cancelled")
        if all(b.oi is not None for b in prices.values()):
            continue
        strike, kind = key
        contract = contracts.get(key)
        if not contract or any(b.lot_size != contract["lot_size"] for b in prices.values()):
            raise ValueError(f"Cannot verify {expiry} {strike} {kind} against NSE")
        sid = contract["exchange_contract_id"]
        cache = f"v1:{day}:{expiry}:{strike}:{kind}:{sid}:{digest}"
        raw = data.store.get("selling_fixed_oi", cache)
        fresh = raw is None
        progress(i, len(groups), f"Checking OI for {expiry} {strike} {kind}")
        if fresh:
            try:
                raw = broker().call(
                    "POST",
                    "/charts/intraday",
                    dict(
                        securityId=sid,
                        exchangeSegment="NSE_FNO",
                        instrument="OPTIDX",
                        interval="1",
                        oi=True,
                        fromDate=f"{day} 09:14:00",
                        toDate=f"{day} 15:30:00",
                    ),
                    "history",
                )
            except BrokerError as exc:
                if "DH-905" in str(exc) or "DH-907" in str(exc) or "HTTP 400" in str(exc):
                    break
                raise
        if not isinstance(raw, dict) or not raw.get("timestamp"):
            break
        candles = bars(raw)
        observations = raw.get("open_interest", raw.get("oi"))
        if not isinstance(observations, list) or len(observations) != len(candles):
            raise ValueError("Missing or misaligned exact-contract OI")
        verified = {}
        for b, oi in zip(candles, observations):
            old = prices.get(b.timestamp)
            if old is None:
                continue
            if b.timestamp in verified or (old.open, old.high, old.low, old.close) != (
                b.open,
                b.high,
                b.low,
                b.close,
            ):
                raise ValueError(
                    f"Conflicting exact history for {expiry} {strike} {kind} at {b.timestamp:%H:%M}"
                )
            if oi is not None:
                verified[b.timestamp] = OptionBar(
                    **b.model_dump(),
                    strike=strike,
                    option_type=kind,
                    expiry=expiry,
                    lot_size=contract["lot_size"],
                    oi=oi,
                ).oi
        if not verified:
            break
        if fresh:
            data.store.put("selling_fixed_oi", cache, raw)
        recovered[key] = verified
    return [
        b.model_copy(update={"oi": recovered[(b.strike, b.option_type)][b.timestamp]})
        if b.oi is None and b.timestamp in recovered.get((b.strike, b.option_type), {})
        else b
        for b in options
    ]


def attach_oi(saved, enriched, day, expiry):
    """Keep original prices and only join OI on the complete contract and exact minute."""
    if enriched.metadata.get("expiry") != str(expiry):
        raise ValueError("Cached OI belongs to another expiry")
    source = {}
    for b in enriched.options:
        if b.expiry != expiry or b.timestamp.date() != day:
            raise ValueError("OI cache contains another expiry or session")
        key = b.timestamp, b.strike, b.option_type
        if key in source:
            raise ValueError("Duplicate OI candle")
        source[key] = b
    options = []
    added = 0
    for bar in saved:
        if bar.timestamp.date() != day or bar.expiry != expiry:
            raise ValueError("Unexpected session or expiry in selected contracts")
        if bar.lot_size != enriched.metadata["lot_size"]:
            raise ValueError(
                f"Verify the saved lot size for {expiry}. NSE lists {enriched.metadata['lot_size']} units."
            )
        obs = source.get((bar.timestamp, bar.strike, bar.option_type))
        if obs is not None and obs.oi is not None and bar.oi is None:
            if obs.lot_size != bar.lot_size:
                raise ValueError("OI contract lot mismatch")
            bar = bar.model_copy(update=dict(oi=obs.oi, iv=bar.iv or obs.iv, spot=bar.spot or obs.spot))
            added += 1
        options.append(bar)
    return options, added


def option_loader(data, broker, req, cancel, progress):
    """Create an isolated per-run history provider. Never rewrite a user's dataset."""
    auth_issue = None

    def load(original, day, options, known):
        nonlocal auth_issue
        expiry = min((b.expiry for b in options), default=None)
        selected = None if req.use_nearest_oi else expiry
        if original.source not in ("dhan_fixed", "dhan_rolling"):
            if req.use_nearest_oi:
                raise ValueError("Nearest expiry requires a Dhan dataset")
            return options, {}
        if selected is None and not req.use_nearest_oi:
            raise ValueError("No expiry in this session. Choose nearest expiry to fetch option history.")
        if selected and any(b.expiry != selected for b in options):
            raise ValueError(
                "Multiple expiries in this session. Choose a single expiry dataset or nearest expiry."
            )
        target = str(selected or "nearest")
        if selected and all(b.oi is not None for b in options):
            return options, {}

        def client():
            if auth_issue:
                raise ValueError(auth_issue)
            return broker()

        try:
            progress(0, 1, f"Checking OI cache for {day}, expiry {target}")
            enriched = load_history(
                data,
                client,
                day,
                original.daily,
                cancel,
                progress,
                selected=selected,
                spot_rows=[b for b in original.spot if b.timestamp.date() == day],
            )
            if selected:
                joined, added = attach_oi(options, enriched, day, expiry)
                if (
                    original.source == "dhan_fixed"
                    and enriched.metadata.get("series", 1) > 1
                    and any(b.oi is None and b.timestamp == known - timedelta(minutes=1) for b in joined)
                ):
                    joined = exact_oi(data, client, day, expiry, enriched, joined, cancel, progress)
                    added = sum(b.oi is not None for b in joined) - sum(b.oi is not None for b in options)
        except (RuntimeError, ValueError) as exc:
            if cancel():
                raise ValueError("Cancelled") from exc
            if "HTTP 401" in str(exc):
                auth_issue = "Dhan HTTP 401. Update the access token in Connection and rerun. Cached sessions remain available."
                raise ValueError(f"OI for {day}, expiry {target}. {auth_issue}") from exc
            raise ValueError(f"OI for {day}, expiry {target}. {exc}") from exc
        audit = dict(
            expiry=enriched.metadata["expiry"],
            original_expiry=str(expiry) if expiry else None,
            source=enriched.source,
            mode="nearest" if req.use_nearest_oi else "selected",
            mapping=enriched.metadata.get("expiry_mapping", "Dated exact NSE contracts"),
        )
        if req.use_nearest_oi:
            return enriched.options, audit
        audit.update(added=added, requested=len(options))
        return joined, audit

    return load


def compare(data, broker, payload, progress, cancel):
    a, z, s = payload.start, payload.end, payload.settings
    versions = list(LABELS)
    if payload.test_flexible_entry:
        s = trial_settings(s)
        versions.append("F")
    daily = data.read(
        data.chunk(
            f"v1:NIFTY:daily:{a - timedelta(days=20)}:{z}",
            lambda: broker().daily(a - timedelta(days=20), z + timedelta(days=1)),
            cancel,
        )
    )
    dates = sorted(b.timestamp.date() for b in daily if a <= b.timestamp.date() <= z)
    if not dates or len(dates) != len(set(dates)):
        raise ValueError("Missing or duplicate daily candles")
    rows = []
    for i, day in enumerate(dates):
        if cancel():
            raise ValueError("Cancelled")
        progress(i, len(dates), f"Checking Nifty expiry for {day}")
        try:
            data_day = load_history(
                data,
                broker,
                day,
                daily,
                cancel,
                lambda n, total, msg: progress(i, len(dates), f"{day} {n}/{total} {msg}"),
                payload.refresh,
            )
            prior = prior_minutes(data_day, day, s, lambda d: minutes(data, broker, d, cancel))

            def load_futures(ds):
                return daily_series(data.store, broker, ds)

            row = {}
            for version in versions:
                if cancel():
                    raise ValueError("Cancelled")
                progress(i, len(dates), f"{day} {version} / {versions[-1]}")
                r = replay_day(data_day, day, s, version, load_futures, prior, cancel)
                r.setdefault("expiry", data_day.metadata["expiry"])
                r.setdefault("lot_size", data_day.metadata["lot_size"])
                if version != versions[-1]:
                    r.pop("management_log", None)
                row[version] = r
        except (ValueError, RuntimeError) as exc:
            if cancel():
                raise ValueError("Cancelled") from exc
            row = {
                k: dict(date=str(day), variant=k, status="incomplete", pnl=None, reason=str(exc))
                for k in versions
            }
        rows.append(row)
    return report(f"Nifty spread comparison {a} through {z}", s, rows, payload.split)


def register(app, data, broker, jobs, require):
    @app.get("/api/selling/log/{key}", dependencies=[Depends(require)])
    def decisions(key: str):
        return list(reversed(data.store.recent("adaptive_minute", "session_id", key, 6000)))

    @app.get("/api/selling/reports", dependencies=[Depends(require)])
    def reports():
        return [
            r
            for r in data.store.summaries("backtest", ["source", "dataset_name", "split"])
            if r.get("source") == "adaptive_oi"
        ]

    @app.post("/api/selling/compare", dependencies=[Depends(require)])
    def start(payload: Comparison):
        def work(progress, cancel):
            result = compare(data, broker, payload, progress, cancel)
            if cancel():
                raise ValueError("Cancelled")
            key = uuid4().hex
            data.store.put("backtest", key, result)
            return dict(backtest_id=key, metrics=result["metrics"])

        return jobs.start("Nifty A-E comparison", work)
