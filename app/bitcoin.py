"""CoinDCX BTC/USDT signals. Session dates identify the UTC opening day."""
import threading
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal

import httpx
from fastapi import Depends

from .coindcx import PAIR, PublicFeed, read_range
from .models import Bar, IST, Model, now_ist
from .sweep_signals import STEP, pivots, scan, validate_bars

DAY = timedelta(days=1)
CONTRACT = dict(symbol="BTC/USDT", pair=PAIR, exchange="CoinDCX", instrument="Perpetual")


class Rules(Model):
    window_hours: Literal[5,8,12,24] = 5
    ignore_swept: bool = True
    weekends: bool = True


class Replay(Rules):
    start: date
    end: date


def opening(day):
    return datetime.combine(day,time.min,timezone.utc).astimezone(IST)


def session_date(stamp):
    return stamp.astimezone(timezone.utc).date()


def closed_until(now):
    return now.replace(minute=now.minute//5*5, second=0, microsecond=0)


def reference_levels(previous, start, rules):
    levels = pivots(previous,start,rules.window_hours)
    for point in levels:
        low = point["kind"] == "low"
        level = point["price"]
        # A swing can be broken only after it becomes known. Equality is a touch.
        broken = next((b.timestamp for b in previous if b.timestamp >= point["known_at"]
                       and (b.low < level if low else b.high > level)),None)
        point["swept_at"] = broken
        point["eligible"] = not rules.ignore_swept or broken is None
    return levels


def analyse(day, previous, current, now, rules):
    start = opening(day)
    end = min(start+DAY,closed_until(now))
    rows = [b for b in current if start <= b.timestamp < end]
    report = dict(date=day, opening=start, closing=start+DAY, candles=rows,
                  window_hours=rules.window_hours, levels=[], events=[], previous=None,
                  bias=None, through=rows[-1].timestamp+STEP if rows else None)
    try:
        validate_bars(previous,start-DAY,start)
    except ValueError as exc:
        return dict(report, stage="incomplete", reason=f"Previous BTC session. {exc}")
    first,last = previous[0].open,previous[-1].close
    bias = "long" if last>first else "short" if last<first else "neutral"
    levels = reference_levels(previous,start,rules)
    report.update(previous=dict(date=day-DAY,open=first,close=last,
                               window_start=start-timedelta(hours=rules.window_hours),window_end=start),
                  prior_candles=previous, bias=bias, levels=levels)
    if end <= start:
        return dict(report,stage="before_open",reason="Waiting for the first completed candle at 05:35 IST")
    try:
        validate_bars(rows,start,end)
    except ValueError as exc:
        return dict(report,stage="incomplete",reason=str(exc))
    if not rules.weekends and day.weekday()>=5:
        return dict(report,stage="weekend",reason="Weekend signals disabled")
    report.update(scan(rows,[p for p in levels if p["eligible"]],bias))
    if report["stage"] == "no_swings":
        report["reason"] = "No eligible swing lows" if bias=="long" else "No eligible swing highs"
    return report


class Bitcoin:
    def __init__(self,store):
        self.store = store
        self.feed = PublicFeed()
        self.live_lock = threading.Lock()
        self.history_lock = threading.Lock()
        self.today = {}

    def history(self, start, end):
        # Only cache complete, validated UTC days. Retrying a missing day
        # should be able to recover it even if its neighbours are cached.
        sessions = {}
        missing = []
        with self.history_lock:
            for n in range((end-start).days+1):
                day = start+n*DAY
                data = self.store.get("btc_futures_5m",str(day))
                if data is not None:
                    try:
                        rows = [Bar.model_validate(b) for b in data]
                        validate_bars(rows,opening(day),opening(day)+DAY)
                        sessions[day] = rows
                        continue
                    except (ValueError,TypeError):
                        pass
                missing.append(day)
            if not missing:
                return sessions
            with httpx.Client(timeout=12) as client:
                while missing:
                    group = [missing.pop(0)]
                    if missing and missing[0]==group[0]+DAY:
                        group.append(missing.pop(0))
                    bars = read_range(client,opening(group[0]),opening(group[-1])+DAY)
                    for day in group:
                        rows = [bars[t] for t in sorted(bars) if session_date(t)==day]
                        sessions[day] = rows
                        try:
                            validate_bars(rows,opening(day),opening(day)+DAY)
                        except ValueError:
                            continue
                        self.store.put("btc_futures_5m",str(day),[b.model_dump(mode="json") for b in rows])
        return sessions

    def live(self, rules):
        self.feed.snapshot()
        with self.live_lock:
            now = now_ist()
            day = session_date(now)
            start,end = opening(day),closed_until(now)
            previous = self.history(day-DAY,day-DAY)[day-DAY]
            self.today = {t:b for t,b in self.today.items() if start <= t < end}
            self.today.update(self.feed.completed(start,end))
            missing = next((t for t in (start+i*STEP for i in range((end-start)//STEP))
                            if t not in self.today),None)
            if missing is not None:
                with httpx.Client(timeout=12) as client:
                    self.today.update(read_range(client,missing,end))
            rows = [self.today[t] for t in sorted(self.today)]
            result = analyse(day,previous,rows,now,rules)
            return dict(contract=CONTRACT,asof=now,session=result,settings=rules,
                        retry_seconds=15 if result["stage"]=="incomplete" else 300)

    def replay(self, rules):
        now = now_ist()
        if rules.start <= date.min or not 0 <= (rules.end-rules.start).days < 31:
            raise ValueError("Choose 1 to 31 consecutive Bitcoin session dates")
        if rules.end >= session_date(now):
            raise ValueError("Use completed Bitcoin sessions ending by 05:30 IST. Use Live for the current session.")
        data = self.history(rules.start-DAY,rules.end)
        reports = [analyse(d,data[d-DAY],data[d],now,rules) for d in sorted(data) if d>=rules.start]
        return dict(contract=CONTRACT,asof=now,sessions=reports,settings=rules,
                    signals=sum(len(s.get("entries",[])) for s in reports),
                    unavailable=sum(s["stage"]=="incomplete" for s in reports))


def register_bitcoin(app,store,require):
    service = Bitcoin(store)
    auth = [Depends(require)]

    @app.get("/api/bitcoin/ticker",dependencies=auth)
    def ticker():
        return service.feed.snapshot()

    @app.post("/api/bitcoin/live",dependencies=auth)
    def live(rules: Rules):
        return service.live(rules)

    @app.post("/api/bitcoin/backtest",dependencies=auth)
    def backtest(rules: Replay):
        return service.replay(rules)

    return service
