"""Read-only Nifty 50 chart data. No order or session commands."""
from datetime import date, datetime, time, timedelta
from threading import Lock

from fastapi import HTTPException

from . import realtime
from .dhan import BrokerError
from .models import Bar, IST, now_ist
from .nifty_bias import index_bias
from .nifty_buy import option_key, spot_chart_signal
from .signal_levels import with_levels
from .nifty_futures import daily_series
from .nifty_reconciliation import reconcile
from .strategy import previous_candle

MINUTE = timedelta(minutes=1)


def closed_index(rows, day, until):
    result = {}
    for bar in rows:
        stamp = bar.timestamp
        if stamp.date() != day or stamp + MINUTE > until:
            continue
        if stamp.second or stamp.microsecond or stamp in result:
            raise ValueError('Expected unique Nifty candles at one-minute boundaries')
        result[stamp] = bar
    return dict(sorted(result.items()))


def setup_details(audit, bias, through):
    """Use the levels known to the engine, never later session highs or lows."""
    key = audit.get('entry_setup') or ''
    long = bias == 'bullish'
    edge = 'low' if long else 'high'
    gap = 'Gap up' if long else 'Gap down'
    levels = []

    def level(label, price, stamp, kind='sweep', upper=None):
        if price is None or not stamp:
            return
        when = datetime.fromisoformat(stamp).astimezone(IST)
        if when.date() == through.date() and when <= through:
            levels.append(dict(label=label, price=price, time=when.isoformat(), kind=kind, upper=upper))

    sweep = audit.get('sweep_candle')
    retest = audit.get('retest_candle')
    name = None
    if key in ('sweep_bullish', 'sweep_bearish'):
        name = 'Double bottom' if long else 'Double top'
        if audit.get('round_entry'):
            name = 'Round-number reversal'
        elif audit.get('single_sweep_entry') or audit.get('initial_rule') == 'one_sweep_from_0945':
            name = '09:45 single sweep'
        level('Opening '+edge, audit.get('sweep_level'), sweep)
        if audit.get('retest_rule') == 'updated_day_extreme_sweep':
            level('Updated '+edge, audit.get('retest_level'), retest)
    elif key == 'early_low_breakdown':
        name = 'Previous low breakdown'
        level('Previous low', audit.get('sweep_level'), sweep)
    elif audit.get('special_rule')=='gap_down_green_low_break':
        name = 'Gap down · Green low break'
        level('Green low', audit.get('confirmation_level'), audit.get('opposite_candle'), 'reversal')
    elif key == 'early_high_rejection':
        name = 'Previous high rejection'
        level('Previous high', audit.get('sweep_level'), sweep)
    elif key == 'early_low_rejection':
        if audit.get('swept_swing_lows'):
            name = 'First candle · Two swing lows'
            for i, swing in enumerate(audit['swept_swing_lows'], 1):
                level(f'Swing low {i}', swing.get('price'), sweep)
        elif audit.get('activation_reason') == 'gap_down_at_least_100_points':
            name = 'Gap down ≥ 100 points'
        else:
            name = 'Previous low rejection'
            level('Previous low', audit.get('sweep_level'), sweep)
    elif key.startswith('gap_anchor_'):
        name = gap+' · Anchor retest'
    elif key.startswith(('gap_second_', 'gap_retracement_')):
        name = gap+(' · Second candle' if key.startswith('gap_second_') else ' · 50–60% retracement')
        if audit.get('retracement_zone_high') is not None:
            level('Zone', audit.get('retracement_zone_low'), retest, 'zone', audit['retracement_zone_high'])
    elif key == 'nifty_stop_reentry':
        name = 'Re-entry after stop'
        level('Reversal', audit.get('level'), through.isoformat(), 'reversal')
    if audit.get('retest_rule') == 'anchor_retest':
        level('Anchor', audit.get('retest_level'), retest, 'retest')
    return dict(setup_label=name, levels=levels)


def markers(record, candles, until):
    """Anchor a signal to its completed candle, even if submission was delayed."""
    found = {}

    def add(row, status):
        if not row:
            return
        audit = row.get('nifty_confirmation') or row
        if audit.get('stage') != 'confirmed':
            return
        raw = audit.get('signal_time') or audit.get('known_at') or row.get('ranking_time')
        bias = audit.get('bias') or row.get('bias')
        if not raw or bias not in ('bullish', 'bearish'):
            return
        known = datetime.fromisoformat(raw).astimezone(IST)
        stamp = known - MINUTE
        if known > until or stamp not in candles:
            return
        close = candles[stamp].close
        recorded = row.get('reference_close') or audit.get('confirmation_close')
        if recorded is not None and abs(close - recorded) > .005:
            raise ValueError('The saved signal close differs from the Nifty history for this candle')
        strike, kind = option_key(close, bias)
        found[known] = dict(time=stamp.isoformat(), known_at=known.isoformat(),
                            direction=bias, price=close, strike=row.get('strike') or strike,
                            option_type=row.get('option_type') or kind,
                            setup=audit.get('entry_setup'), status=status,
                            swing_start=audit.get('retest_candle') or audit.get('sweep_candle') or audit.get('opposite_candle'),
                            entry_time=row.get('entry_time'), **setup_details(audit, bias, stamp))

    add(record.get('chart_signal') or record.get('signal'), 'Signal only')
    for attempt in record.get('attempts', []):
        add(attempt, 'Not entered')
    add(record.get('setup'), 'Pending')
    current = record.get('current')
    if current:
        add(current, 'Entered' if current.get('entry_qty') else 'Pending')
    for trade in record.get('trades', []):
        add(trade, 'Entered')
    return [found[k] for k in sorted(found)]


def pending_sweeps(record, candles):
    """Show an activated opening pattern without implying a confirmed order signal."""
    audit = record.get('chart_signal') or record.get('signal') or record.get('nifty_confirmation') or {}
    if not candles or audit.get('stage') != 'waiting_directional_confirmation':
        return []
    pending = []
    for bias, pattern in audit.get('directions', {}).items():
        if audit.get('bias') not in ('mixed', bias) or not pattern.get('stage', '').startswith('waiting_'):
            continue
        details = setup_details(pattern, bias, next(reversed(candles)))
        if any(level['kind']=='sweep' for level in details['levels']):
            pending.append(dict(direction=bias, time=details['levels'][-1]['time'], **details))
    return pending


def chart_bias(record):
    """Use session bias even when the entry direction changed or a trade was skipped."""
    for row in (record, record.get('chart_signal'), record.get('signal'), record.get('setup'), record.get('current'),
                *record.get('trades', []), *record.get('attempts', [])):
        if not row:
            continue
        audit = row.get('nifty_confirmation') or row
        info = row.get('daily_bias') or audit.get('daily_bias') or {}
        if audit.get('mode') == 'forced_direction' or info.get('reason') == 'explicit_direction_override':
            return dict(bias=None, reason='explicit_direction_override')
        if info.get('bias') in ('bullish', 'bearish', 'mixed', 'skip'):
            return dict(bias=info['bias'], reason=info.get('reason'))
    return None


def chart(day, candles, until, record, source, message, **extra):
    values = list(candles.values())
    missing = sum(int((b.timestamp-a.timestamp)/MINUTE)-1 for a,b in zip(values, values[1:]))
    recorded=markers(record,candles,until)
    def spot_marker(audit):
        match=next((m for m in recorded if m['known_at']==audit['signal_time'] and m['direction']==audit['bias']),None)
        if match:
            return match
        candidate = markers(dict(signal=audit),candles,until)
        return candidate[0] if candidate else None
    if record.get('chart_signal'):
        audit=record['chart_signal']
        first_marker = spot_marker(audit) if audit.get('stage')=='confirmed' and audit.get('signal_time') else None
        first = [first_marker] if first_marker else []
    else:
        first=[m for m in recorded if m['setup']!='nifty_stop_reentry'][:1]
    signals=with_levels(first,candles,spot_marker)
    return dict(date=str(day), source=source, message=message, missing=missing, daily_bias=chart_bias(record),
                candles=[dict(time=t.isoformat(), open=b.open, high=b.high, low=b.low, close=b.close)
                         for t,b in candles.items()],
                signals=signals, watching=[] if signals else pending_sweeps(record, candles), **extra)


class SignalCharts:
    def __init__(self, store, data, broker, config, executor):
        self.store, self.data, self.broker = store, data, broker
        self.config, self.executor = config, executor
        self.lock = Lock()
        self.reference = self.last = self.next_read = self.preview_cache = None
        self.preview_failure = None
        self.scan_cache = {}

    def history(self, key, day, result=None):
        if result is None:result = self.store.get('nifty_buy_result', key)
        if not result or not result.get('sessions'):
            raise HTTPException(404, 'No sessions found in this Nifty buying run')
        sessions = {d['date']: d for d in result['sessions']}
        if day is None:
            day = date.fromisoformat(next((k for k,d in sessions.items() if d['trades']), min(sessions)))
        session = sessions.get(str(day))
        if not session:
            raise HTTPException(404, 'This session is outside the selected run')
        if result.get('dataset_id'):
            dataset = self.store.get('dataset', result['dataset_id']) or {}
            rows = [Bar.model_validate(b) for b in dataset.get('spot', []) if b['timestamp'][:10]==str(day)]
        else:
            with self.store.db() as db:
                ref = db.execute('SELECT id FROM stock_chunks WHERE request_key=?',
                                 (f'v1:NIFTY:minute:{day}:{day}',)).fetchone()
            rows = self.data.read(ref[0], day) if ref else []
        end = datetime.combine(day+timedelta(days=1), time(), IST)
        candles = closed_index(rows, day, end)
        message = session.get('chart_issue') or session.get('reason', '')
        if not candles:
            message = 'No saved Nifty minutes for this session. ' + message
        return chart(day, candles, end, session, 'Backtest', message,
                     dates=sorted(sessions), status=session['status'],
                     saved_first='chart_signal' not in session,chart_issue=session.get('chart_issue'))

    def preview(self, day, bars, until, session=None, market=None):
        if session and session.get('settings'):
            from .stock_execution import session_settings
            settings = session_settings(session)
        else:
            settings = self.config()
        if settings.live_direction != 'auto':
            return {}, 'Forced direction is enabled. A manual signal requires an armed session.'
        key = (day, settings.model_dump_json(), (session or {}).get('id'))
        stamp = (key, until, tuple((b.timestamp,b.open,b.high,b.low,b.close) for b in bars))
        if self.preview_cache and self.preview_cache[0] == stamp:
            return self.preview_cache[1]
        if session and getattr(market,'nifty_daily',None) and session.get('daily_bias'):
            # Prefer the same reconciled inputs as the armed engine.
            self.reference = key, market.nifty_daily, getattr(market,'previous_minutes',None), session['daily_bias']
        if not self.reference or self.reference[0] != key:
            client = self.broker()
            daily = client.daily(day-timedelta(days=20), day)
            prior = previous_candle(daily, day)
            previous = client.spot_history(prior.timestamp.date())
            daily, _ = reconcile(daily, day, previous, self.store)
            info = index_bias(daily, day, settings, lambda days: daily_series(self.store, self.broker, days))
            self.reference = key, daily, previous, info
        _, daily, previous, info = self.reference
        known, audit = spot_chart_signal(bars, daily, day, settings, until, previous, info, cache=self.scan_cache)
        message = ('First confirmed setup today. Preview only, before option and risk checks.'
                   if known else audit.get('reason', 'Watching completed Nifty candles'))
        result = dict(signal=audit, daily_bias=info), message
        self.preview_cache = stamp, result
        return result

    def live(self, now):
        # Coalesce browser tabs and reuse the trading feed when it is up to date.
        with self.lock:
            day = now.date()
            opening = datetime.combine(day, time(9,15), IST)
            closing = datetime.combine(day, time(15,30), IST)
            until = min(closing, now.replace(second=0, microsecond=0))
            if now < opening+MINUTE or day.weekday() >= 5:
                return chart(day, {}, until, {}, 'Live', 'Waiting for a regular market session.', status='closed')
            today = [r for r in self.store.list('stock_session')
                     if r.get('engine')=='nifty_buy' and r['date']==str(day)]
            session = next((r for r in today if r['status'] not in ('closed','skipped')), None)
            session = session or (today[0] if today else {})
            market = getattr(self.executor,'markets',{}).get(session.get('id'))
            key = (day, until)
            if self.last and self.last[0]==key and (now < self.next_read or
                    (now>=closing and len(self.last[1])==375 and not self.last[2])):
                candles, issue = self.last[1:]
            else:
                issue = ''
                try:
                    candles = closed_index(getattr(market,'nifty',[]), day, until)
                    if until-MINUTE not in candles:
                        candles = closed_index(realtime.candles(self.broker(),day,now), day, until)
                    candles = {t:b for t,b in candles.items() if t>=opening}
                except (ValueError, BrokerError) as exc:
                    candles = self.last[1] if self.last and self.last[0][0]==day else {}
                    issue = str(exc)
                self.last = (key, candles, issue)
                self.next_read = now + timedelta(seconds=60 if until-MINUTE in candles and not issue else 12)
            complete = len(candles)==int((until-opening)/MINUTE)
            state = 'closed' if now>=closing else 'live'
            if issue or not complete:
                state = 'delayed'
                issue = issue or ('Incomplete Nifty minutes. Waiting for Dhan.' if candles else 'No Nifty candles returned for today.')
            source = session['mode'].capitalize()+' session' if session else 'Signal preview'
            message = session.get('message','')
            automatic = session.get('settings',{}).get('live_direction')=='auto'
            if not session or (automatic and (session.get('daily_bias') or market is None)):
                if not issue and self.preview_failure and now < self.preview_failure[0]:
                    state, issue = 'delayed', self.preview_failure[1]
                elif not issue:
                    try:
                        preview, note = self.preview(day, list(candles.values()), until, session, market)
                        if session:
                            session = dict(session, chart_signal=preview.get('signal'))
                        else:
                            session, message = preview, note
                        self.preview_failure = None
                    except (ValueError, BrokerError) as exc:
                        state, issue = 'delayed', str(exc)
                        self.preview_failure = now + timedelta(seconds=30), issue
            if not session and self.reference and self.reference[0] == (day, self.config().model_dump_json(), None):
                session = dict(daily_bias=self.reference[3])
            return chart(day, candles, until, session, source, issue or message, status=state)


def register_signals(app, store, auth, broker, config, executor):
    charts = SignalCharts(store, app.state.stock_data, broker, config, executor)
    app.state.signal_charts = charts
    prefix = '/api/nifty-buy/signals'

    @app.get(prefix+'/runs', dependencies=auth)
    def runs():
        now = now_ist()
        return dict(market_hours=now.weekday()<5 and time(9,15)<=now.time()<time(15,30),
                    runs=[dict(id=r['id'], name=r['name'], created_at=r['created_at'])
                          for r in store.summaries('nifty_buy_summary',('name','created_at'))])

    @app.get(prefix+'/history/{key}', dependencies=auth)
    def history(key: str, day: date | None=None):
        return charts.history(key, day)

    @app.get(prefix+'/live', dependencies=auth)
    def live():
        return charts.live(now_ist())
