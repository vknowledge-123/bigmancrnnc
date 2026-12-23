"""Minute replay of Nifty-triggered single-stock intraday positions."""
from datetime import datetime,time,timedelta,date
from .models import IST,Bar
from .jobs import replay_cpu
from .nifty_bias import first_entry,index_bias,breakouts,direction_at
from .dhan import BrokerError
from .strategy import bias_from
from .price_action import entry_signal,shortcut_rejection
from .opening_stock_signals import gap_rejection,is_gap_retracement
from .stock_strategy import ranking_with_sync,entry_confirmation,risk_plan,fill,cost,next_full_candle,holding_deadline
from .stock_data import validate_engine_universe
from .stock_sectors import sector_policy
from .stock_forced_entry import signal as forced_signal,bias_info as forced_bias
from .stock_reentry import window as reentry_window, confirmation as reentry_confirmation
from .stock_nifty_stop import reference as nifty_reference,historical_trigger


def simulate_trade(context,selected,confirmation,known,bias,s,realized=0):
    if s.engine=='stock_options':
        from .stock_option_backtest import simulate_option_trade
        return simulate_option_trade(context,selected,confirmation,known,bias,s,realized)
    side=1 if bias=='bullish' else -1
    index={b.timestamp:b for b in context['stocks'][selected['symbol']]}
    if known not in index:raise ValueError('Missing stock entry-minute price')
    entry=fill(index[known].open,side,s)
    plan=risk_plan(entry,side,Bar.model_validate(confirmation['candle']),selected['tick_size'],s)
    plan['nifty_entry']=nifty_reference(context,known,s)
    qty=plan['quantity'];entry_fee=cost(entry,qty,s);path=[];stamp=known;pending=None
    cutoff=datetime.combine(known.date(),time.fromisoformat(s.nifty.exit_time),IST)
    deadline=holding_deadline(known+timedelta(seconds=1),s)
    while stamp<=cutoff:
        if stamp not in index:raise ValueError(f'Missing stock position candle: {selected["symbol"]} {stamp:%H:%M}')
        bar=index[stamp];reason=None;price=None;observed=stamp+timedelta(minutes=1)
        if stamp>=cutoff:reason='square_off';price=bar.open;observed=stamp
        elif pending:reason=pending;price=bar.open;observed=stamp
        elif deadline is not None and stamp>=deadline.replace(second=0,microsecond=0):
            reason='max_holding_time';price=bar.open;observed=deadline
        elif side*(bar.open-plan['stop'])<=0:reason='cost_sl_gap' if plan['cost_sl_active'] else 'stop_gap';price=bar.open;observed=stamp
        elif (bar.low<=plan['stop'] if side==1 else bar.high>=plan['stop']):reason='cost_sl' if plan['cost_sl_active'] else 'stop';price=plan['stop']
        if not reason:
            nifty_hit=historical_trigger(context,stamp,plan['nifty_entry'],side,s)
            price_hit=s.cost_sl_enabled and side*(plan['cost_sl_trigger']-plan['target'])<0 and side*((bar.high if side==1 else bar.low)-plan['cost_sl_trigger'])>=0
            if not plan['cost_sl_active'] and (price_hit or nifty_hit):
                plan.update(stop=plan['cost_sl_stop'],cost_sl_active=True,cost_sl_activated_at=observed.isoformat(),cost_sl_trigger_bar=stamp.isoformat())
                plan['cost_sl_source']='nifty_points' if nifty_hit else 'stock_r_multiple'
                # OHLC cannot establish whether the reversal preceded the trigger.
                # Use the adverse feasible sequence, before awarding a target.
                if (bar.low<=plan['stop'] if side==1 else bar.high>=plan['stop']):
                    reason='cost_sl';price=plan['stop'];plan['cost_sl_ambiguous_bar']=True
            if not reason and (bar.high>=plan['target'] if side==1 else bar.low<=plan['target']):reason='target';price=plan['target']
        exit_price=price if reason=='target' else fill(price if price is not None else bar.close,-side,s)
        fees=entry_fee+cost(exit_price,qty,s);gross=side*(exit_price-entry)*qty;pnl=gross-fees
        path.append(dict(time=observed.isoformat(),bar_time=stamp.isoformat(),pnl=round(pnl,2),gross_pnl=round(gross,2),fees=round(fees,2),
            kind='exit' if reason else 'minute_close',stop=plan['stop'],cost_sl_active=plan['cost_sl_active']))
        if reason:
            return dict(**selected,**plan,side=side,bias=bias,entry_time=(known+timedelta(seconds=1)).isoformat(),
                entry_price_bar_time=known.isoformat(),entry_fill_model='minute_open_proxy',exit_time=observed.isoformat(),
                exit=exit_price,exit_price_bar_time=stamp.isoformat(),exit_time_model='target_time_minute_open_proxy' if reason=='max_holding_time' else 'minute_observation',reason=reason,
                holding_deadline=deadline.isoformat() if deadline else None,
                pnl=round(pnl,2),gross_pnl=round(gross,2),fees=round(fees,2),stock_confirmation=confirmation,intraday_curve=path)
        if realized+pnl<=-s.daily_loss_limit:pending='daily_loss'
        stamp+=timedelta(minutes=1)
    raise ValueError('No exit candle available')


def replay_day(context,day,s,cancel=lambda:False):
    forced=s.backtest_direction!='auto'
    daily=context.get('nifty_daily') or [context['previous_nifty']]
    info=forced_bias(s.backtest_direction) if forced else index_bias(daily,day,s,context.get('nifty_futures'))
    bias=info['bias'];result=dict(date=str(day),bias=bias,status='skipped',trades=[],attempts=[],pnl=0,daily_bias=info)
    if bias=='skip':result['reason']='Previous Nifty daily candle is a doji';return result
    cursor=datetime.combine(day,time.fromisoformat(s.backtest_entry_time if forced else s.nifty.entry_time),IST)
    cutoff=datetime.combine(day,time.fromisoformat(s.nifty.exit_time),IST)
    while cursor<cutoff and len(result['trades'])<s.trade_limit() and result['pnl']>-s.daily_loss_limit:
        if cancel():raise ValueError('Stock backtest cancelled')
        retry=s.same_stock_reentry() and bool(result['trades'])
        if retry:
            first=result['trades'][0]
            deadline,blocked=reentry_window(result['trades'],s)
            attempt=dict(reentry=True,selected=first['selected_stock'],reason=blocked)
            result['attempts'].append(attempt)
            if blocked:break
            selected=first['selected_stock'];bias=first['bias'];audit=first['nifty_confirmation'];sync=first.get('sector_sync')
            attempt['sector_sync']=sync
            signal=datetime.fromisoformat(first['ranking_time'])
            after=max(datetime.fromisoformat(first['exit_time']),cursor)
            deadline=min(deadline,cutoff-timedelta(seconds=1))
            attempt.update(reentry_deadline=deadline.isoformat(),scan_start=after.isoformat(),nifty_confirmation=audit)
            known,confirmation=reentry_confirmation(context['stocks'][selected['symbol']],day,bias,after,deadline,s)
            if known is None:
                attempt['reason']='No fresh same-stock confirmation within 60 minutes of first entry';break
        else:
            if forced:signal,audit=forced_signal(cursor,s.backtest_direction,'backtest_schedule')
            else:signal,audit=replay_cpu(first_entry,context['nifty'],daily,day,s.nifty,asof=cutoff,scan_start=cursor,
                resume_after=cursor if result['attempts'] and not result['trades'] else None,
                opening_setups=s.opening_setups_version==1,allowed_setups=s.enabled_entry_setups(),early_low_version=s.early_low_rule_version,previous_minutes=context.get('previous_nifty_minutes'),early_low_trend_rule=s.early_low_trend_rule,bias_info=info,round_entry=s.use_index_rules())
            attempt=dict(nifty_confirmation=audit,scan_start=cursor.isoformat())
            result['attempts'].append(attempt)
            if signal is None:attempt['reason']=audit.get('reason','No Nifty confirmation');break
            bias=audit['bias']
            selected,ranks,sync=ranking_with_sync(context,signal,bias,s)
            attempt.update(ranking_time=signal.isoformat(),ranking=ranks,selected=selected,sector_sync=sync)
            if selected is None:
                attempt['reason']=sync['reason'] if sync else 'No eligible positive gainer or negative loser for this bias and sector filter'
                if forced:break
                cursor=signal if not result['trades'] else next_full_candle(signal,s.nifty.pa_timeframe_minutes);continue
            deadline=min(signal+timedelta(minutes=s.confirmation_wait_minutes),cutoff)
            known,confirmation=entry_confirmation(context['stocks'][selected['symbol']],day,bias,signal,deadline,s,nifty_audit=audit)
            if is_gap_retracement(audit):
                blocked=gap_rejection(audit,known or deadline,rows=context['nifty'])
                if blocked:
                    attempt['reason']=blocked
                    cursor=next_full_candle(datetime.fromisoformat(audit['gap_invalidation']['time']))
                    continue
            if known is None or known>=cutoff:
                attempt['reason']='Frozen stock did not confirm within its entry window'
                cursor=deadline if not result['trades'] else next_full_candle(deadline,s.nifty.pa_timeframe_minutes);continue
            if audit.get('single_sweep_entry') or is_gap_retracement(audit):
                price=next((b.open for b in context['nifty'] if b.timestamp==known),None)
                blocked=gap_rejection(audit,known,price=price) or shortcut_rejection(audit,price)
                if blocked:
                    attempt['reason']=blocked
                    cursor=known if not result['trades'] else next_full_candle(known)
                    continue
            if s.nifty.bias_rule_version==2 and not forced:
                events=breakouts(context['nifty'],day,known,s.nifty.adjustment_time)
                changed=next((e for e in events if signal<datetime.fromisoformat(e['time'])<=known and e['bias']!=bias),None)
                if changed:
                    attempt['reason']='Nifty direction changed while waiting for frozen stock'
                    cursor=datetime.fromisoformat(changed['time'])
                    if result['trades']:cursor=next_full_candle(cursor,s.nifty.pa_timeframe_minutes)
                    continue
        try:trade=simulate_trade(context,selected,confirmation,known,bias,s,result['pnl'])
        except ValueError as exc:
            if str(exc).startswith(('Risk or position','Entry is beyond','Invalid target')):
                attempt['reason']=str(exc)
                if forced and not retry:break
                cursor=known if not result['trades'] else next_full_candle(known,s.nifty.pa_timeframe_minutes);continue
            raise
        trade.update(sector_sync=sync,nifty_confirmation=audit,ranking_time=signal.isoformat(),number=len(result['trades'])+1,
            selected_stock=dict(selected),reentry=retry,reentry_deadline=deadline.isoformat() if retry else None)
        result['trades'].append(trade);result['pnl']=round(result['pnl']+trade['pnl'],2)
        attempt['reason']='Entered same-stock re-entry' if retry else 'Entered frozen stock';attempt['stock_confirmation']=confirmation
        cursor=datetime.fromisoformat(trade['exit_time']) if s.same_stock_reentry() else next_full_candle(datetime.fromisoformat(trade['exit_time']),s.nifty.pa_timeframe_minutes)
    if result['trades']:
        result['status']='complete';result['reason']='Daily loss limit' if result['pnl']<=-s.daily_loss_limit else 'Trade limit' if len(result['trades'])>=s.trade_limit() else result['attempts'][-1].get('reason','Session completed')
    else:result['reason']=result['attempts'][-1].get('reason','No entry') if result['attempts'] else 'No entry'
    return result


def run_stock_backtest(data,dataset,s,progress=lambda *a:None,cancel=lambda:False,option_provider=None,futures_loader=None,nifty_history=None):
    validate_engine_universe(dataset['universe'],s.engine)
    if dataset['issues']:raise ValueError('Retry history download: dataset has unresolved coverage issues')
    dates=sorted({b.timestamp.date() for b in data.read(dataset['nifty_minute'])})
    if getattr(option_provider,'calendar',None) is not None:
        dates=sorted(option_provider.calendar)
    if not dates:raise ValueError('No Nifty sessions in the dataset')
    days=[];equity=[];total=0;peak=0;drawdown=0;trades=[]
    for i,day in enumerate(dates):
        if cancel():raise ValueError('Stock backtest cancelled')
        progress(i,len(dates),f'Replaying stocks {day}')
        reconciliation=None
        try:
            context=data.day(dataset,day)
            if not context['nifty']:raise ValueError(f'Missing Nifty minutes on trading day {day}')
            if nifty_history and s.backtest_direction=='auto':
                from .nifty_reconciliation import reconcile
                from .strategy import previous_candle
                prior=context['previous_nifty'].timestamp.date()
                minutes=context.get('previous_nifty_minutes') or []
                if not minutes:
                    try:
                        ref=data.chunk(f'v1:NIFTY:minute:{prior}:{prior}',lambda:nifty_history().spot_history(prior),cancel)
                        minutes=data.read(ref,prior)
                    except (RuntimeError,ValueError):
                        if cancel():raise
                daily,reconciliation=reconcile(context['nifty_daily'],day,minutes,data.store)
                context.update(previous_nifty_minutes=minutes,nifty_daily=daily,previous_nifty=previous_candle(daily,day))
            if futures_loader:context['nifty_futures']=futures_loader
            if option_provider and hasattr(option_provider,'prepare_day'):option_provider.prepare_day(day)
            if option_provider:context['option_provider']=option_provider
            result=replay_day(context,day,s,cancel)
        except (ValueError,KeyError,BrokerError) as exc:
            if cancel():raise
            result=dict(date=str(day),status='incomplete',reason=str(exc),pnl=None,trades=[],attempts=[])
        if reconciliation:result['reconciliation']=reconciliation
        days.append(result)
        if result['status']=='complete':
            for trade in result['trades']:
                for point in trade['intraday_curve']:
                    value=total+point['pnl'];peak=max(peak,value);drawdown=max(drawdown,peak-value)
                    equity.append(dict(time=point['time'],equity=round(value,2)))
                total+=trade['pnl'];trades.append(trade)
    wins=[t for t in trades if t['pnl']>0]
    progress(len(dates),len(dates),'Stock backtest complete')
    return dict(engine=s.engine,pattern_version=2,settings=s.model_dump(mode='json'),universe_id=dataset['universe_id'],
        sector_policy=sector_policy(s.sector_membership_version) if s.sector_filter_version or s.sector_sync_enabled else None,
        sector_index_instruments=dataset.get('sector_index_instruments',{}) if s.sector_sync_enabled else {},
        dataset_name=dataset['name'],start=dataset['start'],end=dataset['end'],days=days,trades=trades,equity_curve=equity,
        metrics=dict(net_pnl=round(total,2),trades=len(trades),wins=len(wins),win_rate=round(100*len(wins)/len(trades),2) if trades else 0,
            max_drawdown=round(drawdown,2),incomplete=sum(d['status']=='incomplete' for d in days),skipped=sum(d['status']=='skipped' for d in days)),
        assumptions=[dataset['universe']['membership_note'],
            (f'Sector synchronization: at least {s.sector_sync_min_candles} completed one-minute candles from 09:15 and at least {s.sector_sync_min_match_pct}% matching Nifty/sector candle colours (doji matches doji). Short sectors must share the rise to Nifty highest completed close; long sectors must share the fall to its lowest completed close, measured from each index open at the same minute. Shorts prefer lowest sector return since open; longs highest. Try the next synchronized sector if no stock passes existing filters. Missing aligned index candles block selection; future candles are excluded. Rankings freeze at the Nifty signal; same-stock re-entry retains the first selection.' if s.sector_sync_enabled else 'Sector synchronization disabled in this snapshot.'),
            (f'Forced first entry: {s.backtest_direction} at {s.backtest_entry_time}:01 IST. Ranking uses the preceding completed minute. Nifty bias/pattern and stock confirmation are bypassed; eligibility, sizing, exits and same-stock re-entry rules remain active. No eligible candidate or insufficient budget skips the scheduled first entry.' if s.backtest_direction!='auto' else 'Automatic Nifty setup selection; no forced backtest direction.'),
            ('Buy nearest-strike call for bullish or put for bearish; always long option premium. Stock SL/target/cost-SL levels use the underlying stock entry reference. Exact option candles determine P&L. Intraminute stock-triggered exits use the option minute close plus slippage because premium at the trigger second is unknown. Historical expiry is explicitly supplied; verify it is the actual nearest expiry for the session.' if s.engine=='stock_options' else 'Cash stock fills and P&L use stock prices.'),
            f'Nifty move cost SL enabled: {s.nifty_cost_sl_enabled}; trigger: {s.nifty_cost_sl_points} favourable points (0 disables), from entry-minute Nifty open in replay and a fresh entry snapshot in live/paper. Intraminute cross-instrument ordering is unknown: initial stop has priority; a trigger and cost-stop touch in one minute assume trigger then stop. This can differ from live ticks. Option cost SL is the underlying entry level and does not guarantee option breakeven.',
            'Enabled Nifty entry setups: '+(', '.join(s.enabled_entry_setups()) or 'none; new entries disabled')+'. Only enabled setups may enter; daily direction and stock confirmation still apply.',
            ('The 09:15 two-low sweep requires a green prior day and a net rise over its final two hours. Other early long triggers also require higher swing highs.' if s.early_low_rule_version>=3 else 'Early long trend rule requires a net rise and higher swing highs.' if s.early_low_trend_rule=='higher_highs' else 'Saved early long trend rule: net rise and higher swing highs and lows.'),
            ('Early long setup: previous daily green and complete 13:30-15:30 minute history using the saved trend rule and strict 2-left/2-right one-minute swings. Activation: previous-day-low touch, opening gap down >=100 points from previous close, or 09:15 candle low strictly below the latest two prior swing lows. Confirmation must be known by 09:20. Version 3 enters directly on the first completed green Nifty candle after activation, with no red-high break or separate stock confirmation. Versions 1/2 retain their saved breakout rules.' if s.needs_previous_nifty_minutes() else 'Early long expansion is disabled or legacy in this snapshot.'),
            'Early high rejection requires a red previous day and a 09:15 Nifty open strictly below its high. The touch of that high and red close below the latest green low must be known by 09:25 IST.',
            'Stock matches compare one-minute candle colours with Nifty 50 from 09:15 through the completed signal minute. Dojis match dojis. The stock and match counts freeze at the first signal.',
            ('Highest match wins among eligible stocks. Ties favour the largest gain for longs or largest fall for shorts versus the previous daily close, then alphabetical symbol. Sector synchronization, if enabled, selects the sector first.' if s.max_stock_match_enabled else 'Rank stocks by percentage change from the previous daily close. Stock matches are informational.'),
            ('Rank each stock once. A stock can qualify through any of its supplied indices. Membership is a fixed user snapshot and weights have no effect on ranking.' if s.sector_filter_version else 'Sector filter disabled; all universe members compete for selection.'),
            ('Opening gap filter: exclude abs((09:15 stock open - previous daily close) / previous daily close * 100) > 2%. Exactly +/-2% remains eligible. Sector and direction filters also apply; all exclusions remain visible in the ranking audit.' if s.opening_gap_filter_version else 'Opening gap filter disabled in this saved strategy.'),
            ('Enter the frozen leader directly on the Nifty signal, without an additional stock-candle confirmation.' if s.entry_trigger=='nifty_signal' else f'Stock confirmation must close within {s.confirmation_wait_minutes} configured minutes after Nifty; no earlier confirmation is reused. Exception: early-long version 3 enters directly on the first qualifying green Nifty candle, without stock confirmation.'),
            'Entry target is confirmation close plus one second. Fill uses that minute open plus slippage as a proxy, not a second-level historical fill.',
            f'Stop/target mode: {s.risk_mode}; percentage SL {s.stop_loss_pct}%, target {s.target_pct}%; candle mode target {s.reward_multiple}R. Prices are tick-rounded.',
            f'Cost SL enabled: {s.cost_sl_enabled}; trigger {s.cost_sl_trigger_r}R from initial price risk, then stop moves to tick-rounded entry. Fees/slippage are not recovered by an entry-price stop.',
            f'Maximum holding time: {s.max_holding_minutes} minutes from entry target (None means legacy session without a time limit). Timed exit uses the deadline minute open plus slippage; one-minute data cannot verify the price at :01. Earlier stops, targets and square-off still apply.',
            'Ambiguous candles assume the original stop first; otherwise a candle touching the cost-SL trigger and entry stop assumes trigger then stop, before target. Stop gaps use adverse opening prices. Activation/exit times are minute observations, not known tick times.',
            'Incomplete sessions are excluded. Broker availability, historical intraday eligibility and exact taxes are not reconstructed. Costs are editable estimates.',
            ('Maximum two trades (or the lower configured limit). Second entry is in the same stock and direction after an SL or cost-SL exit only; both exit and re-entry must be within 60 minutes of first entry. Fresh post-exit one-minute opposite-colour and breakout candles are required, even with direct Nifty entry selected. Target and other exits end the day. No reranking or fresh Nifty pattern for re-entry; no overlapping positions.' if s.same_stock_reentry() else 'No overlapping positions; every new entry requires a fresh Nifty pattern.'),
            'Daily risk limits and stops cannot guarantee maximum realized loss.'])
