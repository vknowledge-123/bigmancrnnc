"""Index-only scanning and entry. Shares the journal, fill and exit path with bought options."""
from datetime import datetime, time, timedelta
from uuid import uuid4

from . import realtime
from .dhan import BrokerError, limit_price, quote_fresh
from .nifty_buy import option_key, reject_initial, reject_reentry, signal_close, signal_for, virtual_premium
from .nifty_buy_minutes import minute_cache, closed_minutes
from .nifty_buy_risk import (MINUTE, InvalidStop, initial_plan, needs_premium_swing, position_size, activate, stop_hit, stop_reason,
                             check_reversal, sync_fill_stop)
from .price_action import MissingPatternData, shortcut_rejection
from .opening_stock_signals import gap_rejection
from .stock_option_execution import place_option
from .stock_strategy import fill


def select_contract(broker, day, strike, kind):
    stream=getattr(broker,'stream',None)
    rows=(stream and stream.day==day and stream.index_options) or broker.master()
    expiry=min((row['expiry'] for row in rows if row['expiry']>=str(day)),default=None)
    if not expiry:
        raise BrokerError('No listed Nifty expiry for this session')
    matches=[row for row in rows if (row['expiry'],row['strike'],row['option_type'])==(expiry,strike,kind)]
    if len(matches)!=1:
        raise BrokerError(f'Expected one Nifty {expiry} {strike} {kind} contract')
    item=matches[0]
    if item['lot_size']<=0 or item['tick_size']<=0 or not item['security_id']:
        raise BrokerError('Invalid Nifty contract metadata')
    return dict(item,instrument='OPTIDX',exchange_segment='NSE_FNO')


def _virtual_quotes(ex,r,b,s,audit,waiting):
    """One optional history read per virtual signal, never on the order thread."""
    if not needs_premium_swing(s):return
    def lookup(stamp,strike,kind):
        contract=select_contract(b,stamp.date(),strike,kind)
        stream=getattr(b,'stream',None)
        if stream:
            cached=stream.history((2,contract['security_id']),ex.clock(),False)
            if stamp in cached:return contract['expiry'],cached[stamp]
        rows=b.option_history(stamp.date(),contract,include_open=True)
        matches=[bar for bar in rows if bar.timestamp==stamp]
        return contract['expiry'],matches[0] if len(matches)==1 else None

    for v in audit.get('virtual_reversals',[]):
        key=(r['id'],v['bias'],v['confirmed_at'])
        future=ex.virtual_quotes.get(key)
        if future is None and waiting:
            ex.virtual_quotes[key]=ex.virtual_reads.submit(virtual_premium,dict(v),s,lookup)
        elif future and future.done() and not future.cancelled() and not future.exception():
            v['premium']=future.result()


def _skip_reentry(ex,r,setup,reason,now):
    ex.reset(r,reason,now)
    start=reject_reentry(r,setup['nifty_confirmation'],reason)
    r['reentry_scan_start']=start.isoformat()
    r['message']=f'{reason}. Watching for a fresh Nifty reversal within the original window.'
    ex.save(r,'nifty_buy_reentry_rejected')


def scan(ex,r,b,market,s,context,now):
    retry=bool(r['trades'])
    if 'setup' not in r:
        with ex.store.monitor.measure('signal'):
            known,audit=signal_for(context['nifty'],context['nifty_daily'],now.date(),s,r['trades'],now,
                bias_info=r.get('daily_bias'),scan_cache=ex.scan_cache,manual=datetime.fromisoformat(r['manual_signal_time']) if r.get('manual_signal_time') else None,
                paper=r['mode']=='paper',live=r['mode']=='live',previous=context.get('previous_nifty_minutes'),
                resume_after=datetime.fromisoformat(r['resume_after']) if r.get('resume_after') and not retry else None,
                rejected_setups={row['setup'] for row in r.get('entry_rejections',[])},
                scan_start=datetime.fromisoformat(r['reentry_scan_start' if retry else 'scan_start'])
                if not retry or 'reentry_scan_start' in r else None)
        _virtual_quotes(ex,r,b,s,audit,known is None)
        r['nifty_confirmation']=audit
        if known is None:
            r.update(status='watching',message=audit.get('reason') or audit['stage'])
            if audit['stage'] in ('finished','doji','setups_disabled'):
                r['status']='closed'
                market.close()
                ex.markets.pop(r['id'],None)
            ex.save(r)
            return
        close=signal_close(context['nifty'],known)
        strike,kind=option_key(close,audit['bias'])
        r['bias']=audit['bias']
        r['setup']=dict(nifty_confirmation=audit,ranking_time=known.isoformat(),reference_close=close,
                        strike=strike,option_type=kind,reentry=retry)
        ex.save(r,'nifty_buy_signal')
    setup=r['setup']
    known=datetime.fromisoformat(setup['ranking_time'])
    eligible=known+timedelta(seconds=1)
    deadline=known+timedelta(seconds=s.entry_window_seconds)
    if retry:deadline=min(deadline,datetime.fromisoformat(setup['nifty_confirmation']['reentry_deadline']))
    now=ex.clock()
    if now<eligible:
        ex.prepare(b,r,known)
        if not getattr(b,'stream',None):return
    if now>deadline:
        if retry:
            return _skip_reentry(ex,r,setup,'Missed Nifty option entry window',now)
        ex.reset(r,'Missed Nifty option entry window',now)
        ex.save(r)
        return
    if 'option_contract' not in setup:
        with ex.store.monitor.measure('strike'):setup['option_contract']=select_contract(b,known.date(),setup['strike'],setup['option_type'])
        ex.save(r,'nifty_buy_contract_frozen')
    contract=setup['option_contract']
    # Also validate a setup frozen before a restart. Never substitute a different
    # contract after the signal has been recorded.
    if (contract['strike'],contract['option_type'])!=option_key(setup['reference_close'],r['bias']):
        raise BrokerError('Frozen Nifty option does not match the 100-point strike rule')
    sid=contract['security_id']
    premiums={}
    if needs_premium_swing(s):
        _,premiums,issue=minute_cache(ex,b,contract,known.date()).poll(now)
        if not premiums:
            r['message']=issue or 'Loading selected option minutes for the swing stop'
            ex.save(r)
            return
    if ex.clock()<eligible:return
    snapshots=realtime.quotes(b,[sid],s.quote_age_seconds)
    q,spot=snapshots.get(sid),snapshots.get('13')
    now=ex.clock()
    if not quote_fresh(q,now,s.quote_age_seconds) or not quote_fresh(spot,now,s.quote_age_seconds,False):
        r['message']='Waiting for fresh Nifty spot and option depth'
        ex.save(r)
        return
    blocked=(gap_rejection(setup['nifty_confirmation'],now,rows=context['nifty'],price=spot['ltp'])
             or shortcut_rejection(setup['nifty_confirmation'],spot['ltp']))
    if blocked:
        ex.reset(r,blocked,now)
        ex.save(r,'opening_range_rejected')
        return
    if (q['ask']-q['bid'])/q['ask']*10000>s.max_spread_bps:
        r['message']='Waiting for a narrower Nifty option spread'
        ex.save(r)
        return
    price=limit_price(q,1,contract['tick_size'],s.limit_buffer_ticks) if r['mode']=='live' else fill(q['ask'],1,s)
    try:
        with ex.store.monitor.measure('risk'):
            plan=initial_plan(spot['ltp'],price,1 if r['bias']=='bullish' else -1,s,known,
                              closed_minutes(context['nifty'],known),premiums.get,setup['nifty_confirmation'])
            if plan['stop']>=q['ltp']:
                raise InvalidStop('Premium is already at or below the selected protective stop')
            plan.update(position_size(plan,price,contract['lot_size'],s,setup['nifty_confirmation']))
            qty=plan['quantity']
    except InvalidStop as exc:
        if retry:
            return _skip_reentry(ex,r,setup,str(exc),now)
        resume=s.live_direction=='auto' and reject_initial(r,setup['nifty_confirmation'],str(exc),s)
        ex.reset(r,str(exc),now)
        if resume:
            r['message']=f'{exc}. Watching for another enabled Nifty setup.'
            ex.save(r,'nifty_buy_initial_rejected')
            return
        r['status']='closed'
        market.close()
        ex.markets.pop(r['id'],None)
        ex.save(r,'closed')
        return
    if r['mode']=='live':
        ex.checks(b,r,known,sid,1,qty,price,'NSE_FNO','the Nifty option')
    ex.consume(r)
    now=ex.clock()
    if r['exit_requested'] or now>deadline or now.time()>=time.fromisoformat(s.nifty.exit_time):
        ex.save(r)
        return
    if not quote_fresh(q,now,s.quote_age_seconds) or not quote_fresh(spot,now,s.quote_age_seconds,False):
        raise BrokerError('Nifty entry quotes became stale during order checks')
    ticket=dict(contract,**plan,underlying_security_id='13',
        underlying_entry=spot['ltp'],underlying_side=plan['exit_direction'],nifty_entry=spot['ltp'],
        decision_price=q['ask'],side=1,bias=r['bias'],entry=price,entry_limit=price,
        entry_time=now.isoformat(),submitted_at=now.isoformat(),entry_not_before=eligible.isoformat(),
        ranking_time=known.isoformat(),reference_close=setup['reference_close'],reentry=retry,
        nifty_confirmation=setup['nifty_confirmation'],correlation='nby-'+uuid4().hex[:24],
        cash=0.,fees=0.,qty=0,entry_qty=0,entry_value=0.,fills={},bracket=[])
    place_option(ex,r,b,ticket,price,s,now)


def monitor(ex,r,b,s,now,underlying,q):
    """Fresh quotes own execution. Closed Nifty minutes also catch unsampled excursions."""
    t=r['current']
    direction=t['exit_direction']
    spot=premium=None
    if quote_fresh(underlying,now,s.quote_age_seconds,False):
        t.pop('underlying_issue',None)
        t['last_underlying_quote']=underlying
        spot=underlying['ltp']
    else:
        t['underlying_issue']='Waiting for fresh Nifty spot for target and trailing triggers. Premium SL stays active.'
    if quote_fresh(q,now,s.quote_age_seconds,False):
        premium=q['ltp']
    sync_fill_stop(t,s)
    if t['stop']<=0 or (not t['cost_sl_active']
                         and t['stop']>=t['entry_value']/t['entry_qty']):
        t['exit_reason']='invalid_fill_stop'
        return
    if stop_hit(t,premium):
        t['exit_reason']=stop_reason(t)
        return
    if spot is not None and direction*(spot-t['target'])>=0:
        t['exit_reason']='target'
        return
    first=t.setdefault('monitor_from',now.isoformat() if r['mode']=='live' else t['entry_time'])
    cache=minute_cache(ex,b,t,now.date())
    candles,options,issue=cache.poll(now)
    t['minute_issue']=issue
    if options:
        t['last_option_minute']=options[max(options)].model_dump(mode='json')
    was_cost=t['cost_sl_active']
    was_trailing=t.get('trail_active')
    # Never use the pre-fill portion of a live minute to arm either trail.
    since=datetime.fromisoformat(t.get('checked_from',first))
    stamp=since.replace(second=0,microsecond=0)
    if stamp<since:stamp+=MINUTE
    pending_history=False
    while stamp+MINUTE<=now:
        bar=candles.get(stamp)
        option=options.get(stamp)
        # A quote can arm the cost stop mid-minute. Never apply that stop
        # to an earlier low in a bar whose sequence is unknown.
        armed=datetime.fromisoformat(t['cost_sl_activated_at']) if t.get('cost_sl_activated_at') else None
        if not option:
            pending_history=True
            stamp+=MINUTE
            continue
        if not armed or armed<=stamp:
            if stop_hit(t,option.low):
                t.update(exit_reason=stop_reason(t),exit_candle=stamp.isoformat())
                return
        elif option.low<=t['initial_stop']:
            # An earlier low through the original SL is actionable even if
            # a later quote moved the stop to cost before this minute arrived.
            t.update(exit_reason='stop',exit_candle=stamp.isoformat())
            return
        if not bar or pending_history:
            # Keep the cursor for delayed history. Only evaluate the already
            # active premium stop beyond a gap, never arm a trail out of order.
            pending_history=True
            stamp+=MINUTE
            continue
        favourable=bar.high if direction==1 else bar.low
        if direction*(favourable-t['target'])>=0:
            t['exit_reason']='target'
        if not t.get('exit_reason'):
            activate(t,s,favourable,stamp+MINUTE)
            if t['cost_sl_active'] and (not armed or armed<=stamp+MINUTE):
                if stop_hit(t,option.close):t['exit_reason']='cost_sl'
        t['checked_from']=(stamp+MINUTE).isoformat()
        if t.get('exit_reason'):
            t['exit_candle']=stamp.isoformat()
            return
        stamp+=MINUTE
    activate(t,s,spot,now)
    if not was_cost and t['cost_sl_active']:ex.save(r,'nifty_buy_cost_stop')
    if not was_trailing and t.get('trail_active'):ex.save(r,'nifty_buy_three_minute_trail')
    if stop_hit(t,premium):
        t['exit_reason']=stop_reason(t)
        return
    if t.get('trail_active'):
        try:
            if check_reversal(t,candles,now):
                t['exit_reason']='three_minute_reversal'
        except MissingPatternData as exc:
            t['minute_issue']=str(exc)+'. Waiting for complete Nifty minutes.'
