"""Reconcile Nifty 50 spot prices without rewriting broker history."""
import csv
import hashlib
import io
import math
from datetime import datetime, time, timedelta

import httpx

from .models import IST, Bar
from .strategy import previous_candle


FIELDS = ('open', 'high', 'low', 'close')
ARCHIVE = 'https://nsearchives.nseindia.com/content/indices/ind_close_all_{:%d%m%Y}.csv'


def prices(bar):
    return {field: getattr(bar, field) for field in FIELDS}


def parse_nse(raw, day):
    rows = csv.DictReader(io.StringIO(raw.decode('utf-8-sig')))
    matches = [r for r in rows if (r.get('Index Name') or '').strip().upper() == 'NIFTY 50'
               and (r.get('Index Date') or '').strip() == day.strftime('%d-%m-%Y')]
    if len(matches) != 1:
        raise ValueError('Expected exactly one dated Nifty 50 row')
    names = ('Open Index Value', 'High Index Value', 'Low Index Value', 'Closing Index Value')
    values = dict(zip(FIELDS, (float(matches[0][key]) for key in names)))
    if not all(math.isfinite(x) for x in values.values()):
        raise ValueError('Invalid NSE price')
    return prices(Bar(timestamp=datetime.combine(day, time(), IST), **values))


def exchange_day(store, day):
    url = ARCHIVE.format(day)
    key = day.isoformat()
    cached = store.get('nse_nifty_daily_v1', key)
    if cached and cached.get('url') == url and cached.get('date') == key:
        return cached
    response = httpx.get(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'text/csv,*/*'}, timeout=8)
    response.raise_for_status()
    record = dict(url=url, date=key, ohlc=parse_nse(response.content, day),
                  sha256=hashlib.sha256(response.content).hexdigest())
    store.put('nse_nifty_daily_v1', key, record)
    return record


def reconcile(daily, session, minutes, store, *, intraday_gap=False):
    """Return a session-local daily series and a serializable audit of its prior bar."""
    prior = previous_candle(daily, session)
    day = prior.timestamp.date()
    start = datetime.combine(day, time(9, 15), IST)
    end = start + timedelta(minutes=375)
    bars = sorted((b for b in minutes if start <= b.timestamp < end), key=lambda b: b.timestamp)
    original = prices(prior)
    audit = dict(session=str(day), daily=original, minute_count=len(bars), status='incomplete',
                 warnings=[], gap_source='daily', intraday_requested=intraday_gap)
    if len(bars) != 375 or any(b.timestamp != start + timedelta(minutes=i) for i,b in enumerate(bars)):
        audit['warnings'].append('Expected 375 unique regular-session minutes from 09:15 through 15:29 IST. Daily prices retained.')
        return daily, audit
    minute = dict(open=bars[0].open, high=max(b.high for b in bars),
                  low=min(b.low for b in bars), last=bars[-1].close)
    audit['minute'] = minute
    repeated = 1
    for b in reversed(bars[:-1]):
        if prices(b) != prices(bars[-1]) or b.volume != bars[-1].volume:
            break
        repeated += 1
    if repeated >= 5:
        audit['warnings'].append(f'Identical OHLC and volume in the final {repeated} minutes. Minute range excluded.')
    differences = [k for k in FIELDS if round(original[k], 2) != round(minute['last' if k == 'close' else k], 2)]
    audit.update(differences=differences, status='matched')
    if differences or repeated >= 5:
        try:
            record = exchange_day(store, day)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, csv.Error):
            audit.update(status='unverified')
            audit['warnings'].append('NSE verification unavailable. Daily prices retained and minute override blocked.')
            return daily, audit
        official = record['ohlc']
        changed = [k for k in FIELDS if round(original[k], 2) != round(official[k], 2)]
        audit.update(official=official, source_url=record['url'], sha256=record['sha256'],
                     corrected_fields=changed, status='corrected' if changed else 'verified')
        if changed:
            daily = [b.model_copy(update=official) if b.timestamp == prior.timestamp else b for b in daily]
    if intraday_gap and repeated < 5:
        audit.update(gap_source='regular_minutes', gap_range=dict(high=minute['high'], low=minute['low']))
    return daily, audit
