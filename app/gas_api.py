"""Read-only MCX NATURALGAS-FUT data and analysis endpoints."""
import csv
import threading
import time
from collections import defaultdict
from datetime import date, timedelta

import httpx
from fastapi import Depends, HTTPException

from .dhan import BrokerError, MarketRateLimit, bars
from .gas_signals import STEP, analyse, session_hours
from .models import Model, now_ist

MASTER = "https://images.dhan.co/api-data/api-scrip-master-detailed.csv"


def nearest(rows, today):
    futures = set()
    for row in rows:
        if (row.get("EXCH_ID"), row.get("SEGMENT"), row.get("INSTRUMENT"),
            row.get("UNDERLYING_SYMBOL"), row.get("SYMBOL_NAME")) != (
                "MCX", "M", "FUTCOM", "NATURALGAS", "NATURALGAS"):
            continue
        expiry = date.fromisoformat(row["SM_EXPIRY_DATE"][:10])
        if expiry >= today:
            futures.add((expiry, str(row["SECURITY_ID"])))
    if not futures:
        raise BrokerError("No unexpired standard NATURALGAS future in the Dhan master")
    expiry, sid = min(futures)
    if not sid.isdigit() or int(sid) == 0 or sum(d == expiry for d, _ in futures) != 1:
        raise BrokerError("Ambiguous Natural Gas contract identity")
    return dict(symbol="NATURALGAS-FUT", expiry=str(expiry), security_id=sid,
                exchange_segment="MCX_COMM", instrument="FUTCOM")


def load_contract(today):
    try:
        with httpx.stream("GET", MASTER, timeout=45) as response:
            response.raise_for_status()
            lines = response.iter_lines()
            fields = next(lines).lstrip("\ufeff")
            # Parse only potentially matching rows of the large public master.
            candidates = (line for line in lines if "NATURALGAS" in line and "FUTCOM" in line)
            return nearest(csv.DictReader(candidates, fieldnames=next(csv.reader([fields]))), today)
    except (httpx.HTTPError, StopIteration, KeyError, ValueError, TypeError, csv.Error):
        raise BrokerError("Could not read Natural Gas futures from the Dhan instrument master") from None


def fetch(client, contract, start, end, asof):
    payload = dict(securityId=contract["security_id"], exchangeSegment="MCX_COMM",
                   instrument="FUTCOM", interval="5", oi=False,
                   fromDate=f"{start} 08:55:00", toDate=f"{end} 23:59:59")
    try:
        candles = bars(client.call("POST", "/charts/intraday", payload, "history"))
    except MarketRateLimit:
        raise
    except BrokerError as exc:
        if "HTTP 401" in str(exc):
            raise BrokerError("Dhan HTTP 401. Refresh your access token in Connection and retry.") from None
        raise
    result = defaultdict(list)
    seen = set()
    hours = {}
    for bar in sorted(candles, key=lambda b:b.timestamp):
        stamp = bar.timestamp
        day = stamp.date()
        if not start <= day <= end or stamp + STEP > asof:
            continue
        # Dhan timestamps bars at their start. A row stamped exactly at
        # the MCX close is outside the session, even in multi-day responses.
        if day not in hours:
            hours[day] = session_hours(day)
        opening, closing = hours[day]
        if not opening <= stamp < closing:
            continue
        if stamp in seen or stamp.second or stamp.microsecond or stamp.minute % 5:
            raise BrokerError(f"Duplicate or misaligned MCX candle at {stamp:%Y-%m-%d %H:%M}")
        seen.add(stamp)
        result[day].append(bar)
    return dict(result)


class GasRange(Model):
    start: date
    end: date


class GasAnalysis:
    def __init__(self, store, broker):
        self.store, self.broker = store, broker
        self.lock = threading.Lock()
        self.last_live = None
        self.history = {}

    def contract(self, today):
        cached = self.store.get("gas_contract", str(today))
        if cached is None:
            cached = load_contract(today)
            self.store.put("gas_contract", str(today), cached)
        return cached

    def read(self, contract, start, end, now):
        # Keep complete sessions in memory per expiry and ID. Retry empty
        # dates periodically so holidays don't force a full download every bar.
        today = now.date()
        first = start - timedelta(days=10)
        key = (contract["expiry"], contract["security_id"])
        if self.history.get("key") != key:
            self.history = dict(key=key, days={}, empty_until={})
        cache = self.history["days"]
        empty_until = self.history["empty_until"]
        clock = time.monotonic()
        missing = []
        for i in range((end-first).days+1):
            day = first + timedelta(days=i)
            if day == today or (day not in cache and empty_until.get(day,0) <= clock):
                missing.append(day)
        if missing:
            fresh = fetch(self.broker(), contract, min(missing), max(missing), now)
            for day in missing:
                if day >= today:
                    continue
                rows = fresh.get(day, [])
                opening, closing = session_hours(day)
                if (len(rows) == (closing-opening)//STEP and
                        all(b.timestamp == opening+i*STEP for i,b in enumerate(rows))):
                    cache[day] = rows
                elif not rows:
                    empty_until[day] = clock + 900
        else:
            fresh = {}
        return {d:rows for d,rows in {**fresh, **cache}.items() if first <= d <= end and rows}

    def live(self):
        with self.lock:
            now = now_ist()
            day = now.date()
            contract = self.contract(day)
            slot = now.replace(minute=now.minute//5*5, second=0, microsecond=0)
            if self.last_live and self.last_live[0] == slot and time.monotonic() < self.last_live[1]:
                return self.last_live[2]
            sessions = self.read(contract, day, day, now)
            session = analyse(day, sessions, now)
            last = session["through"] or session_hours(day)[0]
            lag = now - last
            delayed = session["stage"] in ("no_data","incomplete") and STEP <= lag < 2*STEP
            delay = 12 if delayed else 300
            result = dict(contract=contract, asof=now, session=session, retry_seconds=delay)
            self.last_live = slot, time.monotonic()+delay, result
            return result

    def replay(self, request):
        with self.lock:
            now = now_ist()
            start, end = request.start, request.end
            if end < start or (end-start).days >= 31:
                raise ValueError("Select 1 to 31 calendar days")
            if start < date.min + timedelta(days=10):
                raise ValueError("Choose a valid contract date")
            if end > now.date() or (end == now.date() and now < session_hours(end)[1]):
                raise ValueError("Choose completed sessions for the backtest. Use Live for today.")
            contract = self.contract(now.date())
            sessions = self.read(contract, start, end, now)
            reports = []
            for i in range((end-start).days+1):
                day = start + timedelta(days=i)
                if day.weekday() < 5 or day in sessions:
                    reports.append(analyse(day, sessions, now))
            if not any(row["candles"] for row in reports):
                raise ValueError("No candles for this date range on the current Natural Gas contract")
            return dict(contract=contract, asof=now, sessions=reports,
                        signals=sum(r["stage"]=="confirmed" for r in reports),
                        unavailable=sum(r["stage"] in ("incomplete","no_data") for r in reports))


def register_gas(app, store, broker, require):
    service = GasAnalysis(store, broker)
    auth = [Depends(require)]

    @app.get("/api/natural-gas/live", dependencies=auth)
    def live():
        try:
            return service.live()
        except MarketRateLimit as exc:
            raise HTTPException(429, str(exc), headers={"Retry-After": str(exc.retry_after)}) from None

    @app.post("/api/natural-gas/backtest", dependencies=auth)
    def backtest(request: GasRange):
        try:
            return service.replay(request)
        except MarketRateLimit as exc:
            raise HTTPException(429, str(exc), headers={"Retry-After": str(exc.retry_after)}) from None
