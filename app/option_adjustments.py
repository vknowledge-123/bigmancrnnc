"""One additive, protected credit spread; original and adjustment exit as a group."""
from datetime import datetime,time,timedelta
from .models import IST
from .nifty_bias import replay_entry,breakouts
from .price_action import entry_not_before,MissingPatternData
from .strategy import strikes,fill_price,trading_cost,payoff_summary,exit_reason
from .delta_selection import historical_delta_legs,add_entry_greeks,DeltaSelectionError
from .spread_filters import StructureRejected
from .research_risk import size_for_budget,allowance,RiskBudgetRejected
from .market_context import market_context
from .adaptive_greeks import historical_exposure,hedge_gate


class EntrySkipped(ValueError):pass


class AdjustmentDataError(ValueError):
    def __init__(self,message,**audit):
        super().__init__(message);self.audit=audit


def adjusted_day(dataset,day,s,cancelled=lambda:False,risk_budget=0):
    result=dict(date=str(day),status='skipped',pnl=None,adjustments=[])
    entry,audit=replay_entry(dataset.spot,dataset.daily,day,s)
    result.update(bias=audit['bias'],daily_bias=audit.get('daily_bias'),entry_confirmation=audit)
    if entry is None:result['reason']=audit.get('reason','No confirmation');return result
    spot={b.timestamp:b for b in dataset.spot if b.timestamp.date()==day}
    index={(b.timestamp,b.expiry,b.strike,b.option_type):b for b in dataset.options if b.timestamp.date()==day}
    expiries=sorted({b.expiry for b in dataset.options if b.timestamp.date()==day and b.expiry>=day})
    if not expiries:raise ValueError('No option expiry available at entry')
    expiry=expiries[0];cutoff=datetime.combine(day,time.fromisoformat(s.exit_time),IST)
    adaptive=s.management_mode=='adaptive_v1'
    events=[] if adaptive else breakouts(dataset.spot,day,cutoff,s.adjustment_time)
    books=[];path=[];attempted=False;pending=None;cash=0.;entry_fees=0.
    management_log=[];latest_context=None

    def rows_at(book,stamp):
        rows={}
        for leg in book['selected_legs']:
            row=index.get((stamp,expiry,leg['strike'],leg['option_type']))
            if row is None:raise AdjustmentDataError(f'Missing fixed-contract candle: {stamp:%H:%M} {leg["strike"]}{leg["option_type"]} ({book["name"]})',
                bias=result['bias'],daily_bias=result.get('daily_bias'),entry_confirmation=audit,adjustments=result['adjustments'],expiry=str(expiry),
                data_issue=dict(timestamp=stamp.isoformat(),expiry=str(expiry),strike=leg['strike'],option_type=leg['option_type'],basket=book['name']))
            rows[leg['role']]=row
        return rows

    def enter(stamp,direction,config,name):
        nonlocal cash,entry_fees
        if stamp not in spot:raise ValueError('Missing entry-time Nifty candle')
        selection=None
        if config.selection_mode=='delta':
            try:legs,selection=historical_delta_legs(dataset,stamp,expiry,direction,config)
            except DeltaSelectionError as exc:raise AdjustmentDataError(f'{name} delta selection: {exc}',expiry=str(expiry),selection_issue=True,
                bias=result['bias'],daily_bias=result.get('daily_bias'),entry_confirmation=audit,adjustments=result['adjustments']) from exc
        else:legs=strikes(spot[stamp].open,direction,config)
        book=dict(name=name,bias=direction,strategy='iron_condor' if config.strategy=='iron_condor' else 'bull_put_spread' if direction=='bullish' else 'bear_call_spread',
            selected_legs=legs,entry_price_bar_time=stamp.isoformat(),entry_time=(stamp+timedelta(seconds=1)).isoformat(),
            entry_fill_model='minute_open_proxy',expiry=str(expiry),spot=spot[stamp].open,selection=selection)
        rows=rows_at(book,stamp);sizes={r.lot_size for r in rows.values()}
        if len(sizes)!=1 or min(sizes)<=1:raise ValueError('Invalid or inconsistent historical lot sizes')
        lot=sizes.pop()
        if books and lot!=books[0]['lot_size']:raise ValueError('Adjustment lot size differs from original position')
        if books:
            lots=books[0]['quantity']//lot;risk=None
        else:
            lots,risk=size_for_budget(dataset,stamp,expiry,legs,lot,config,risk_budget)
        qty=lot*lots;prices={l['role']:fill_price(rows[l['role']].open,l['side']>0,config) for l in legs}
        if books and adaptive:
            positions=[dict(l,quantity=l['side']*b['quantity']) for b in books for l in b['selected_legs']]
            proposed=[dict(l,quantity=l['side']*qty) for l in legs]
            try:
                current=historical_exposure(index,spot,stamp-timedelta(minutes=1),expiry,positions,s)
                added=historical_exposure(index,spot,stamp-timedelta(minutes=1),expiry,proposed,s)
                allowed,reason=hedge_gate(current['totals']['delta'],added['totals']['delta'],path[-1]['pnl'] if path else None)
                book['adaptive_gate']=dict(allowed=allowed,reason=reason,current=current,proposed=added)
            except ValueError as exc:raise EntrySkipped('Current Greeks unavailable; no new exposure: '+str(exc)) from exc
            if not allowed:raise EntrySkipped(reason)
        if risk:result['risk_allocation']=risk
        if risk_budget:
            total=allowance(legs,prices,qty,config,reserve=not books)
            total+=sum(allowance(b['selected_legs'],b['prices'],b['quantity'],s) for b in books)
            if total>risk_budget:raise RiskBudgetRejected('Entry prices exceed the reserved group risk budget')
        summary=payoff_summary(legs,prices,qty)
        if not config.min_credit<=summary['credit_points']<config.wing_width:raise EntrySkipped('Net credit outside configured bounds')
        if summary['expiry_max_loss']+sum(b['expiry_max_loss'] for b in books)>s.capital_limit:raise EntrySkipped('Combined theoretical loss exceeds capital limit')
        fees=sum(trading_cost(p,qty,config) for p in prices.values());cash+=summary['credit_cash']-fees;entry_fees+=fees
        book.update(summary,quantity=qty,lot_size=lot,prices=prices,entry_fees=fees);books.append(book)
        return book

    try:main=enter(entry,audit['bias'],s,'original')
    except (EntrySkipped,StructureRejected,RiskBudgetRejected) as exc:result['reason']=str(exc);return result
    stamp=entry
    while stamp<=cutoff:
        if cancelled():raise ValueError('Backtest cancelled')
        reason='square_off' if stamp>=cutoff else pending
        if adaptive and reason:
            management_log.append(dict(asof=stamp.isoformat(),action=reason,decision='Exit all baskets using frozen original-credit thresholds or square-off; no new hedge'))
        if adaptive and not reason:
            latest_context=market_context(dataset.spot,dataset.daily,day,stamp,s.adjustment_time)
            record=dict(asof=stamp.isoformat(),spot=latest_context['spot'],gap_status=latest_context['gap_status'],
                level_events=latest_context['level_events'],management_event=latest_context['management_event'],action='hold')
            try:
                exposure=historical_exposure(index,spot,stamp-timedelta(minutes=1),expiry,
                    [dict(l,quantity=l['side']*b['quantity']) for b in books for l in b['selected_legs']],s)
                record['greeks']=exposure['totals']
            except ValueError as exc:record['greeks_issue']=str(exc)
            management_log.append(record)
        if not reason and not attempted:
            if adaptive:
                event=latest_context['management_event']
                if event and (stamp<=entry or event['bias']==main['bias']):event=None
            else:event=next((e for e in events if datetime.fromisoformat(e['time'])==stamp and stamp>entry and e['bias']!=main['bias']),None)
            if event:
                attempted=True;record=dict(event=event,status='pending');result['adjustments'].append(record)
                try:
                    if adaptive and path and path[-1]['pnl']>=0:
                        raise EntrySkipped('Hold: position is not losing; no additional exposure')
                    config=s.model_copy(update={'strategy':'credit_spread','directional_adjustment':False})
                    hedge=enter(stamp,event['bias'],config,'adjustment')
                    record.update(status='entered',entry_time=hedge['entry_time'],bias=event['bias'])
                except (EntrySkipped,StructureRejected,RiskBudgetRejected) as exc:
                    record.update(status='skipped',reason=str(exc))
                    if adaptive:attempted=False
                except ValueError as exc:
                    record.update(status='incomplete',reason=str(exc));raise
                if adaptive:management_log[-1].update(action=record['status'],decision=record.get('reason','Protected adjustment entered; original exit thresholds retained'))
        exits=[];exit_fees=0.;value=0.
        for book in books:
            rows=rows_at(book,stamp)
            if any(r.lot_size!=book['lot_size'] for r in rows.values()):raise ValueError('Historical lot size changed during position')
            prices={l['role']:fill_price(getattr(rows[l['role']],'open' if reason else 'close'),l['side']<0,s) for l in book['selected_legs']}
            fees=sum(trading_cost(p,book['quantity'],s) for p in prices.values());exit_fees+=fees
            value+=sum(l['side']*prices[l['role']]*book['quantity'] for l in book['selected_legs']);exits.append((prices,fees))
        pnl=cash+value-exit_fees;observed=stamp if reason else stamp+timedelta(minutes=1)
        path.append(dict(time=observed.isoformat(),bar_time=stamp.isoformat(),kind='exit_open' if reason else 'minute_close',pnl=round(pnl,2),
            gross_pnl=round(pnl+entry_fees+exit_fees,2),fees=round(entry_fees+exit_fees,2),baskets=len(books)))
        if reason:
            fills=[]
            for book,(prices,fees) in zip(books,exits):
                book['legs']=[dict(**l,entry=book['prices'][l['role']],exit=prices[l['role']],quantity=book['quantity'],
                    gross_pnl=l['side']*(prices[l['role']]-book['prices'][l['role']])*book['quantity']) for l in book['selected_legs']]
                book.update(status='closed',exit_time=stamp.isoformat(),fees=round(book['entry_fees']+fees,2),
                    pnl=round(sum(l['gross_pnl'] for l in book['legs'])-book['entry_fees']-fees,2))
                add_entry_greeks(dataset,dict(settings=s.model_dump(),days=[book]))
                fills.extend(dict(l,role=book['name']+'_'+l['role'],basket=book['name'],entry_time=book['entry_time']) for l in book['legs'])
            positive=[p for p in path if p['pnl']>0]
            result.update(status='closed',reason=reason,pnl=round(pnl,2),bias=main['bias'],strategy=main['strategy'],expiry=str(expiry),spot=main['spot'],
                entry_time=main['entry_time'],entry_price_bar_time=entry.isoformat(),entry_fill_model='minute_open_proxy',exit_time=stamp.isoformat(),
                quantity=main['quantity'],lot_size=main['lot_size'],credit_cash=sum(b['credit_cash'] for b in books),fees=round(entry_fees+exit_fees,2),
                legs=fills,baskets=books,entry_greeks={'method':'per_basket','note':'Greeks calculated at each basket entry; inspect basket audit.'},
                intraday_curve=path,intraday_summary=dict(first_profit=positive[0] if positive else None,best=max(path,key=lambda p:p['pnl']),
                    worst=min(path,key=lambda p:p['pnl']),profitable_observations=len(positive),observations=len(path)))
            if adaptive:result.update(adaptive_context=latest_context,management_log=management_log,
                frozen_exit_credit=main['credit_cash'],management_version=1)
            return result
        pending=exit_reason(pnl,main['credit_cash'] if adaptive else sum(b['credit_cash'] for b in books),s);stamp+=timedelta(minutes=1)
    raise ValueError('Missing exit observation')


def run_adjusted_backtest(dataset,request,progress,cancelled):
    days=sorted({b.timestamp.date() for b in dataset.spot if request.start_date<=b.timestamp.date()<=request.end_date})
    if not days:raise ValueError('No spot sessions exist within this date range')
    results=[];curve=[];total=0.;peak=0.;drawdown=0.
    for i,day in enumerate(days):
        if cancelled():raise ValueError('Backtest cancelled')
        progress(i,len(days),f'Replaying original and adjustment {day}')
        try:r=adjusted_day(dataset,day,request.settings,cancelled,request.research_risk_budget)
        except (ValueError,KeyError) as exc:
            if cancelled():raise
            r=dict(date=str(day),status='incomplete',pnl=None,reason=str(exc))
            if isinstance(exc,AdjustmentDataError):r.update(exc.audit)
            if isinstance(exc,MissingPatternData):r['spot_data_issue']=True
        results.append(r)
        if r['status']=='closed':
            for p in r['intraday_curve']:
                equity=total+p['pnl'];peak=max(peak,equity);drawdown=max(drawdown,peak-equity)
                curve.append(dict(time=p['time'],equity=round(equity,2)))
            total+=r['pnl']
    closed=[r for r in results if r['status']=='closed'];wins=[r['pnl'] for r in closed if r['pnl']>0];losses=[r['pnl'] for r in closed if r['pnl']<0]
    progress(len(days),len(days),'Adjustment backtest complete')
    return dict(source=dataset.source,dataset_name=dataset.name,settings=request.settings.model_dump(),days=results,start_date=str(request.start_date),end_date=str(request.end_date),
        equity_curve=curve,metrics=dict(net_pnl=round(total,2),trades=len(closed),win_rate=round(100*len(wins)/len(closed),2) if closed else 0,
            max_drawdown=round(drawdown,2),profit_factor=round(sum(wins)/abs(sum(losses)),3) if losses else None,
            incomplete=sum(r['status']=='incomplete' for r in results),skipped=sum(r['status']=='skipped' for r in results)),
        assumptions=['Two completed daily candles define the initial bias. Mixed bias uses the first allowed Nifty confirmation; later day-high/low close breakouts restrict new entry direction.',
            'From 10:15, a completed minute starting at or after 10:15 must close strictly beyond the day extreme known before that minute. First possible adjustment is 10:16:01.',
            ('One filled opposite adjustment. Rejected checks may retry on later confirmed events.' if request.settings.management_mode=='adaptive_v1' else 'One opposite protected credit-spread adjustment attempt per original position; same expiry, lots and strike-selection settings. The original remains open.'),
            ('Adaptive v1 monitors completed-minute levels and current estimated portfolio Greeks; one adverse day-extreme close or two-close daily/swing break can propose a hedge. It must reduce absolute delta by at least 10% while the original is losing. Original-credit target/stop stay fixed. Round numbers and Fibonacci are context, not standalone triggers.' if request.settings.management_mode=='adaptive_v1' else 'Original and adjustment share one profit target, stop and daily loss limit, using combined net P&L and combined credit. Exits close all baskets.'),
            'Entry uses the signal-minute open plus slippage as a proxy for close + 1 second. Simultaneous fills are assumed; real broker execution is sequential.',
            'Risk is checked at minute close; exit is next minute open. Square-off uses the configured minute open. Missing exact-contract data excludes the session.',
            'Capital filter conservatively sums spread expiry losses. Historical margin and bid/ask are not reconstructed; costs are estimates. Adding a spread does not guarantee loss reduction.'])
