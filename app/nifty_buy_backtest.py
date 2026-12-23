"""Replay a long Nifty option with spot triggers and exact, fixed-contract premiums."""
from collections import defaultdict
from datetime import datetime, time, timedelta

from .models import IST
from .price_action import shortcut_rejection
from .opening_stock_signals import gap_rejection
from .nifty_buy import spot_chart_signal, option_key, reject_initial, reject_reentry, signal_close, signal_for, virtual_premium
from .nifty_buy_gaps import MissingPremium
from .nifty_buy_risk import (InvalidStop, initial_plan, position_size, activate, stop_hit, stop_reason,
                             check_reversal, MINUTE, needs_premium_swing, sweep_extreme, latest_swing)
from .stock_strategy import cost, fill, holding_deadline
from .strategy import previous_candle
from .nifty_reconciliation import reconcile


class ShortcutRejected(ValueError):
    """Spot returned inside the opening range before the simulated fill."""



def simulate(spot, options, expiry, known, audit, s, realized, cancel, loader=None,contracts=None,
             allow_entry_delay=False):
    bias=audit['bias']
    reference=signal_close(spot.values(),known)
    strike,kind=option_key(reference,bias)
    label=f'{expiry} {strike} {kind}'
    fetched=False
    def exact(stamp):
        nonlocal fetched
        if contracts is not None:return contracts.bar(stamp,strike,kind)
        key=(stamp,expiry,strike,kind)
        if key not in options and loader and not fetched:
            fetched=True
            rows=loader(known.date(),expiry,strike,kind)
            for b in rows:
                if (b.timestamp.date(),b.expiry,b.strike,b.option_type)!=(known.date(),expiry,strike,kind):
                    raise ValueError('Wrong contract in Nifty option history')
                k=(b.timestamp,expiry,strike,kind)
                old=options.get(k)
                if old and any(getattr(old,x)!=getattr(b,x) for x in ('open','high','low','close','lot_size')):
                    raise ValueError(f'Dhan fixed candle conflicts with saved {label} at {b.timestamp:%H:%M}')
                options[k]=b
        return options.get(key)
    def pair(stamp):
        if stamp not in spot:raise ValueError(f'Missing Nifty spot candle at {stamp:%H:%M}')
        if stamp==entry_minute:
            blocked=(gap_rejection(audit,stamp,rows=spot,price=spot[stamp].open)
                     or shortcut_rejection(audit,spot[stamp].open))
            if blocked:raise ShortcutRejected(blocked)
        bar=exact(stamp)
        if not bar:raise ValueError(f'Missing exact Nifty option {label} at {stamp:%H:%M}')
        return spot[stamp],bar
    direction=1 if bias=='bullish' else -1
    cutoff=datetime.combine(known.date(),time.fromisoformat(s.nifty.exit_time),IST)
    entry_minute=known
    try:
        underlying,option=pair(known)
    except MissingPremium:
        # Keep the confirmed strike and expiry. Only the fill may move one minute.
        if allow_entry_delay and not audit.get('reentry_deadline') and known+MINUTE<cutoff:
            entry_minute=known+MINUTE
            underlying,option=pair(entry_minute)
        else:
            # Report a missing risk candle together with a missing entry candle.
            if needs_premium_swing(s):
                try:
                    pivot=sweep_extreme(spot,known,direction,audit) or latest_swing(spot,known,direction)
                    exact(pivot.timestamp)
                except (InvalidStop,MissingPremium):
                    pass
            raise
    entry=fill(option.open,1,s)
    plan=initial_plan(underlying.open,entry,direction,s,known,spot,exact,audit)
    if entry_minute!=known:
        plan.update(scheduled_entry_time=(known+timedelta(seconds=1)).isoformat(),
                    entry_delay_minutes=1,entry_price_source='delayed_minute_open')
        if contracts is not None:
            plan['entry_missing_minutes']=sorted(row['timestamp'] for row in contracts.missing.values())
            contracts.missing.clear()
    plan.update(position_size(plan,entry,option.lot_size,s,audit))
    qty=plan['quantity']
    plan.update(entry=entry,underlying_entry=underlying.open)
    entry_time=entry_minute+timedelta(seconds=1)
    deadline=holding_deadline(entry_time,s)
    stamp=entry_minute
    curve=[]
    while stamp<=cutoff:
        if cancel():raise ValueError('Cancelled')
        index,bar=pair(stamp)
        if bar.lot_size!=option.lot_size:raise ValueError(f'Lot size changed for {label}')
        reason=None
        at_open=True
        if stamp>=cutoff:reason='square_off'
        elif deadline and stamp>=deadline.replace(second=0):reason='max_holding_time'
        elif stop_hit(plan,bar.open):reason=stop_reason(plan,True)
        elif (index.open-plan['target'])*direction>=0:reason='target'
        else:
            activate(plan,s,index.open,stamp)
            if stop_hit(plan,bar.open):
                reason=stop_reason(plan,True)
            else:
                at_open=False
                favourable=index.high if direction==1 else index.low
                if stop_hit(plan,bar.low):reason=stop_reason(plan)
                elif (favourable-plan['target'])*direction>=0:reason='target'
                else:
                    # An intraminute high/low becomes observable at the close.
                    # Do not apply a new cost stop to a possibly earlier premium low.
                    activate(plan,s,favourable,stamp+MINUTE)
                    if stop_hit(plan,bar.close):reason=stop_reason(plan)
                    elif check_reversal(plan,spot,stamp+MINUTE):reason='three_minute_reversal'
        source='minute_open' if at_open else 'minute_close'
        raw=bar.open if at_open else bar.close
        if reason in ('stop','cost_sl'):
            if plan.get('cost_sl_activated_at')!=(stamp+MINUTE).isoformat():
                source='premium_stop'
                raw=plan['stop']
        exit_price=fill(raw,-1,s)
        gross=(exit_price-entry)*qty
        fees=cost(entry,qty,s)+cost(exit_price,qty,s)
        pnl=round(gross-fees,2)
        if not reason and realized+pnl<=-s.daily_loss_limit:reason='daily_loss'
        observed=stamp if at_open else stamp+MINUTE
        if reason=='max_holding_time':observed=deadline
        mark=index.open if at_open else index.close
        curve.append(dict(time=observed.isoformat(),spot=mark,premium=exit_price,pnl=pnl,
                          premium_open=bar.open,premium_high=bar.high,premium_low=bar.low,premium_close=bar.close,
                          stop=plan['stop'],stop_basis=plan['stop_basis'],cost_sl_active=plan['cost_sl_active'],
                          trail_active=plan['trail_active'],trail_level=plan.get('trail_level')))
        if reason:
            return dict(**plan,date=str(known.date()),bias=bias,side=1,option_type=kind,strike=strike,expiry=str(expiry),
                        reference_close=reference,entry_time=entry_time.isoformat(),
                        exit_time=observed.isoformat(),exit=exit_price,
                        exit_price_bar_time=stamp.isoformat(),exit_source=source,
                        reason=reason,fees=round(fees,2),gross_pnl=round(gross,2),pnl=pnl,intraday_curve=curve,
                        nifty_confirmation=audit,reentry=bool(audit.get('reentry_deadline')))
        stamp+=MINUTE
    raise ValueError('Missing Nifty square-off observation')


def run(dataset,s,progress=lambda *a:None,cancel=lambda:False,prior_loader=None,option_loader=None,futures_loader=None,contracts=None,
        allow_entry_delay=False,reconciliation_store=None,use_intraday_gap_range=False):
    spot=defaultdict(dict)
    options=defaultdict(dict)
    for bar in dataset.spot:spot[bar.timestamp.date()][bar.timestamp]=bar
    for bar in dataset.options:
        options[bar.timestamp.date()][bar.timestamp,bar.expiry,bar.strike,bar.option_type]=bar
    sessions=[]
    for i,day in enumerate(sorted(spot)):
        if cancel():raise ValueError('Cancelled')
        progress(i,len(spot),f'Replaying Nifty options {day}')
        attempt=dict(date=str(day),status='skipped',trades=[],pnl=0,reason='No signal')
        sessions.append(attempt)
        try:
            previous=None
            daily=dataset.daily
            if s.backtest_direction=='auto' and (s.needs_previous_nifty_minutes() or reconciliation_store is not None):
                prior=previous_candle(daily,day)
                if prior.close>prior.open or reconciliation_store is not None:
                    previous=list(spot.get(prior.timestamp.date(),{}).values())
                    if not previous and prior_loader:
                        try:previous=prior_loader(prior)
                        except (ValueError,RuntimeError):
                            if cancel() or (s.needs_previous_nifty_minutes() and prior.close>prior.open):raise
                    if reconciliation_store is not None:
                        daily,attempt['reconciliation']=reconcile(daily,day,previous or [],reconciliation_store,
                                                                intraday_gap=use_intraday_gap_range)
                        prior=previous_candle(daily,day)
                    if s.needs_previous_nifty_minutes() and prior.close>prior.open and not previous:
                        raise ValueError('Missing previous-session Nifty minutes for early long setup')
            end=datetime.combine(day,time.fromisoformat(s.nifty.exit_time),IST)
            scan_start=None
            resume_after=None
            while len(attempt['trades'])<s.trade_limit() and attempt['pnl']>-s.daily_loss_limit:
                if cancel():raise ValueError('Cancelled')
                known,audit=signal_for(list(spot[day].values()),daily,day,s,attempt['trades'],end,
                                       gap_range=attempt.get('reconciliation',{}).get('gap_range'),
                                       previous=previous,futures=futures_loader,scan_start=scan_start,
                                       resume_after=resume_after,
                                       rejected_setups={row['setup'] for row in attempt.get('entry_rejections',[])})
                if 'chart_signal' not in attempt and s.backtest_direction=='auto' and audit.get('daily_bias'):
                    # Save the spot signal separately. Rejected premiums, scheduled trading
                    # hours and order retries must never redefine the chart's first entry.
                    if known and s.nifty.entry_time=='09:16' and not audit.get('skipped_setups'):
                        attempt['chart_signal']=audit.copy()
                    else:
                        try:
                            _,attempt['chart_signal']=spot_chart_signal(
                                list(spot[day].values()),daily,day,s,max(spot[day])+MINUTE,previous,
                                audit['daily_bias'],gap_range=attempt.get('reconciliation',{}).get('gap_range'))
                        except ValueError as exc:
                            attempt['chart_issue']=str(exc)
                if not attempt['trades'] and (known or not attempt.get('entry_rejections')):
                    attempt['signal']=audit
                if not known or known>=end:
                    if not attempt['trades']:
                        attempt['reason']=attempt.get('shortcut_rejections',[{}])[-1].get('reason') or audit.get('reason','No signal before square-off')
                        if attempt.get('entry_rejections'):
                            last=attempt['entry_rejections'][-1]
                            gap=last.get('gap_invalidation')
                            attempt['reason']=((gap['reason']+' ') if gap else '')+f"{last['signal_time'][11:16]} {last['setup']} skipped. "+last['reason']+'. No later qualifying setup.'
                    break
                # A later expiry appearing only after entry cannot change this trade.
                expiry=contracts.expiry if contracts is not None else min((k[1] for k in options[day] if k[0]<=known),default=None)
                if expiry is None:raise ValueError('Missing Nifty option premiums for this session')
                try:
                    trade=simulate(spot[day],options[day],expiry,known,audit,s,attempt['pnl'],cancel,option_loader,contracts,
                                   allow_entry_delay=allow_entry_delay and not attempt['trades'])
                    if contracts is not None:trade.update(contracts.provenance(trade['strike'],trade['option_type']))
                except ShortcutRejected as exc:
                    attempt.setdefault('shortcut_rejections',[]).append(dict(signal_time=known.isoformat(),reason=str(exc)))
                    resume_after=known
                    continue
                except InvalidStop as exc:
                    if attempt['trades']:
                        scan_start=reject_reentry(attempt,audit,str(exc))
                        continue
                    if s.backtest_direction=='auto' and reject_initial(attempt,audit,str(exc),s):
                        resume_after=known
                        continue
                    cancelled=audit.get('gap_invalidation')
                    attempt['reason']=(f"{cancelled['reason']} Separate {known:%H:%M} signal skipped. {exc}"
                                       if cancelled else str(exc))
                    break
                attempt['trades'].append(trade)
                attempt.update(pnl=round(attempt['pnl']+trade['pnl'],2),status='complete',reason=trade['reason'])
        except (ValueError,RuntimeError) as exc:
            if cancel():raise
            attempt.update(status='incomplete',trades=[],pnl=None,reason=str(exc))
        if contracts is None and needs_premium_swing(s):
            def reference(stamp,strike,kind):
                expiry=min((k[1] for k in options[day] if k[0]<=stamp),default=None)
                return expiry,options[day].get((stamp,expiry,strike,kind))
            for v in attempt.get('signal',{}).get('virtual_reversals',[]):
                v['premium']=virtual_premium(v,s,reference)
        progress(i+1,len(spot),str(day))
    return summarize(sessions,s,dataset.name,dataset.source)


def trade_metrics(trades):
    total=peak=drawdown=0.
    for trade in trades:
        for mark in trade['intraday_curve']:
            equity=total+mark['pnl']
            peak=max(peak,equity)
            drawdown=max(drawdown,peak-equity)
        total=round(total+trade['pnl'],2)
        peak=max(peak,total)
        drawdown=max(drawdown,peak-total)
    count=len(trades)
    wins=sum(t['pnl']>0 for t in trades)
    losses=sum(t['pnl']<0 for t in trades)
    return dict(net_pnl=total if count else None,trades=count,wins=wins,
                losses=losses,flat=count-wins-losses,reentries=sum(bool(t.get('reentry')) for t in trades),
                avg_net_pnl=round(total/count,2) if count else None,
                win_rate=round(100*wins/count,2) if count else None,
                max_drawdown=round(drawdown,2) if count else None)


def setup_performance(sessions):
    """Keep each stop re-entry with the setup that initiated that session's trade."""
    groups={}
    for day in sessions:
        if day['status']=='incomplete':continue
        setup=None
        for trade in day['trades']:
            if not setup or not trade.get('reentry'):
                audit=trade.get('nifty_confirmation') or {}
                setup=audit.get('entry_setup') or 'unknown'
                if audit.get('round_sweep_entry'):setup='round_sweep_'+trade['bias']
                elif audit.get('round_entry'):setup='round_'+trade['bias']
                if audit.get('single_sweep_entry'):setup='single_sweep_'+trade['bias']
            trade['setup']=setup
            groups.setdefault(setup,[]).append(trade)
    rows=[dict(setup=key,**trade_metrics(group)) for key,group in groups.items()]
    return sorted(rows,key=lambda r:(-r['net_pnl'],r['setup']))


def summarize(sessions,s,name,source):
    trades=[t for d in sessions if d['status']!='incomplete' for t in d['trades']]
    metrics=trade_metrics(trades)
    metrics.update(incomplete=sum(day['status']=='incomplete' for day in sessions),
                   skipped=sum(day['status']=='skipped' for day in sessions))
    return dict(engine='nifty_buy',dataset_name=name,source=source,settings=s.model_dump(mode='json'),
                sessions=sessions,metrics=metrics,setup_performance=setup_performance(sessions))
