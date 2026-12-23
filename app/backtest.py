from datetime import datetime, time, timedelta

from .models import IST
from .delta_selection import historical_delta_legs, DeltaSelectionError, add_entry_greeks
from .price_action import entry_signal, entry_not_before, MissingPatternData
from .jobs import replay_cpu
from .nifty_bias import replay_entry, daily_bias
from .spread_filters import StructureRejected
from .research_risk import size_for_budget, allowance, RiskBudgetRejected
from .strategy import bias_from, previous_candle, strikes, fill_price, trading_cost, payoff_summary, exit_reason


def run_backtest(dataset, request, progress=lambda *a:None, cancelled=lambda:False):
    if request.settings.management_mode=='adaptive_oi':
        from .selling_replay import replay_dataset
        return replay_dataset(dataset,request,progress,cancelled)
    if request.settings.directional_adjustment or request.settings.management_mode=='adaptive_v1':
        from .option_adjustments import run_adjusted_backtest
        return run_adjusted_backtest(dataset,request,progress,cancelled)
    settings=request.settings
    spot={b.timestamp:b for b in dataset.spot}
    index={(b.timestamp,b.expiry,b.strike,b.option_type):b for b in dataset.options}
    dates=sorted({b.timestamp.date() for b in dataset.spot if request.start_date<=b.timestamp.date()<=request.end_date})
    if not dates:
        raise ValueError('No spot sessions exist within this date range')
    results=[]; curve=[]; cumulative=0; peak=0; drawdown=0
    for n,day in enumerate(dates):
        if cancelled():
            raise ValueError('Backtest cancelled')
        progress(n+1,len(dates),f'Replaying {day}')
        result={'date':day.isoformat(),'status':'incomplete','pnl':None}
        try:
            previous=previous_candle(dataset.daily,day)
            bias_info=daily_bias(dataset.daily,day,settings.bias_rule_version)
            bias=bias_info['bias'];result['daily_bias']=bias_info
            result.update(bias=bias,previous_date=previous.timestamp.date().isoformat(),previous_open=previous.open,previous_close=previous.close)
            result['strategy']=('bull_put_spread' if bias=='bullish' else 'bear_call_spread' if bias=='bearish' else 'no_trade') if settings.strategy=='credit_spread' else 'iron_condor'
            if bias=='skip':
                result.update(status='skipped',reason='Previous session was a doji')
                results.append(result); continue
            entry,confirmation=replay_cpu(replay_entry,dataset.spot,dataset.daily,day,settings)
            result['entry_confirmation']=confirmation
            if entry is None:
                result.update(status='skipped',reason=confirmation.get('reason','No entry confirmation'))
                results.append(result);continue
            bias=confirmation['bias'];result['bias']=bias
            result['strategy']=('bull_put_spread' if bias=='bullish' else 'bear_call_spread') if settings.strategy=='credit_spread' else 'iron_condor'
            cutoff=datetime.combine(day,time.fromisoformat(settings.exit_time),IST)
            if entry not in spot:
                raise ValueError('Entry-time Nifty spot candle is missing')
            expiries=sorted({b.expiry for b in dataset.options if b.expiry>=day and
                (b.timestamp.date()==day if settings.entry_confirmation=='price_action' else b.timestamp==entry)})
            if not expiries:
                raise ValueError('No option expiry available at entry')
            expiry=expiries[0]
            if settings.selection_mode=='delta':
                legs,selection=historical_delta_legs(dataset,entry,expiry,bias,settings)
                result['selection']=selection
            else:
                legs=strikes(spot[entry].open,bias,settings)
            result.update(spot=spot[entry].open,expiry=expiry.isoformat(),selected_legs=legs)

            def at(stamp):
                rows={}
                for leg in legs:
                    key=(stamp,expiry,leg['strike'],leg['option_type'])
                    if key not in index:
                        available=[b.strike for b in dataset.options if b.timestamp==stamp
                                   and b.expiry==expiry and b.option_type==leg['option_type']]
                        result['data_issue']=dict(timestamp=stamp.isoformat(),expiry=str(expiry),
                            strike=leg['strike'],option_type=leg['option_type'],
                            available_min=min(available) if available else None,
                            available_max=max(available) if available else None)
                        raise ValueError(f'Missing fixed-contract candle: {stamp:%H:%M} {leg["strike"]}{leg["option_type"]}')
                    rows[leg['role']]=index[key]
                return rows

            initial=at(entry)
            sizes={b.lot_size for b in initial.values()}
            if len(sizes)!=1:
                raise ValueError('Historical lot sizes disagree')
            lot_size=sizes.pop()
            lots,risk=size_for_budget(dataset,entry,expiry,legs,lot_size,settings,request.research_risk_budget)
            quantity=lot_size*lots
            if risk:result['risk_allocation']=risk
            if lot_size<=1:
                raise ValueError('Invalid Nifty historical lot size: enter units per lot, not the number of lots')
            prices={l['role']:fill_price(initial[l['role']].open,l['side']>0,settings) for l in legs}
            summary=payoff_summary(legs,prices,quantity)
            if risk and allowance(legs,prices,quantity,settings)>request.research_risk_budget:
                raise RiskBudgetRejected('Entry prices exceed the reserved risk budget; no fill simulated')
            result.update(spot=spot[entry].open,expiry=expiry.isoformat(),quantity=quantity,lot_size=lot_size,**summary)
            if not settings.min_credit<=summary['credit_points']<settings.wing_width:
                result.update(status='skipped',reason='Net credit outside configured bounds')
                results.append(result); continue
            if summary['expiry_max_loss']>settings.capital_limit:
                result.update(status='skipped',reason='Theoretical spread loss exceeds capital limit')
                results.append(result); continue
            fees=sum(trading_cost(prices[l['role']],quantity,settings) for l in legs)
            cash=summary['credit_cash']-fees
            pending_reason=None; path=[]
            stamp=entry
            while stamp<=cutoff:
                rows=at(stamp)
                if any(b.lot_size!=lot_size for b in rows.values()):
                    raise ValueError('Historical lot size changed during a trade')
                reason='square_off' if stamp>=cutoff else pending_reason
                field='open' if reason else 'close'
                exits={l['role']:fill_price(getattr(rows[l['role']],field),l['side']<0,settings) for l in legs}
                exit_fees=sum(trading_cost(exits[l['role']],quantity,settings) for l in legs)
                pnl=cash+sum(l['side']*exits[l['role']]*quantity for l in legs)-exit_fees
                observed=stamp if reason else stamp+timedelta(minutes=1)
                path.append(dict(time=observed.isoformat(),bar_time=stamp.isoformat(),
                    kind='exit_open' if reason else 'minute_close',pnl=round(pnl,2),
                    gross_pnl=round(pnl+fees+exit_fees,2),fees=round(fees+exit_fees,2)))
                if reason:
                    fills=[dict(**l,entry=prices[l['role']],exit=exits[l['role']],quantity=quantity,
                        gross_pnl=l['side']*(exits[l['role']]-prices[l['role']])*quantity) for l in legs]
                    result.update(status='closed',reason=reason,pnl=round(pnl,2),entry_time=entry_not_before(entry,settings).isoformat(),
                        entry_price_bar_time=entry.isoformat(),entry_fill_model='minute_open_proxy' if settings.entry_confirmation=='price_action' else 'minute_open',
                        exit_time=stamp.isoformat(),fees=round(fees+exit_fees,2),legs=fills)
                    break
                pending_reason=exit_reason(pnl,summary['credit_cash'],settings)
                stamp+=timedelta(minutes=1)
            positive=[p for p in path if p['pnl']>0]
            result.update(intraday_curve=path,intraday_summary=dict(
                first_profit=positive[0] if positive else None,
                best=max(path,key=lambda p:p['pnl']),worst=min(path,key=lambda p:p['pnl']),
                profitable_observations=len(positive),observations=len(path)))
            for point in path:
                equity=cumulative+point['pnl']; peak=max(peak,equity); drawdown=max(drawdown,peak-equity)
                curve.append(dict(time=point['time'],equity=round(equity,2)))
            cumulative+=result['pnl']
        except (StructureRejected,RiskBudgetRejected) as exc:
            result.update(status='skipped',reason=str(exc),pnl=None)
        except (ValueError,KeyError) as exc:
            result.update(status='incomplete',reason=str(exc),pnl=None)
            if isinstance(exc,MissingPatternData):result['spot_data_issue']=True
            if isinstance(exc,DeltaSelectionError):
                result.update(selection_issue=True,expiry=expiry.isoformat())
        results.append(result)
    closed=[r for r in results if r['status']=='closed']
    wins=[r['pnl'] for r in closed if r['pnl']>0]
    losses=[r['pnl'] for r in closed if r['pnl']<0]
    output=dict(source=dataset.source,dataset_name=dataset.name,settings=settings.model_dump(),days=results,
        start_date=str(request.start_date),end_date=str(request.end_date),
        equity_curve=curve,metrics=dict(net_pnl=round(cumulative,2),trades=len(closed),
            win_rate=round(len(wins)/len(closed)*100,2) if closed else 0,
            max_drawdown=round(drawdown,2),profit_factor=round(sum(wins)/abs(sum(losses)),3) if losses else None,
            incomplete=sum(r['status']=='incomplete' for r in results),skipped=sum(r['status']=='skipped' for r in results)),
        assumptions=['Previous completed daily open/close only; doji skips the session.',
            'When price action is enabled, require a strict opening-range sweep (09:15-09:17 one-minute lows/highs), unless the directional opening gap exceeds the previous daily high/low. Pattern scanning starts after the closed activation candle, no earlier than the configured entry time. Initial move, retest, and confirmation occur on separate completed stages. Entry is at the next minute open after confirmation; no confirmation means no trade.',
            'Point mode uses entry-minute spot open. Delta mode estimates Black-Scholes delta from previous-minute closes with configured rate/yield and expiry at 15:30 IST; these are not historical broker Greeks. Selected strikes stay fixed. Nearest expiry in dataset is used.',
            'Price-action order target is one second after confirmation closes. One-minute history cannot price that second: entry uses the same minute option open plus adverse slippage as a proxy. This does not validate second-level execution. Simultaneous leg fills are a simulation assumption.',
            'Risk evaluated at completed minute closes; exit at NEXT minute open. Square-off at scheduled minute open.',
            'Intraday P&L estimates closing all legs after slippage and costs; minute closes are timestamped when the candle completes. The final observation is the simulated exit open. No observations after exit.',
            'No intraminute high/low path is invented. Stop overshoot is possible; no historical bid/ask reconstruction.',
            'Fees and turnover charges are configurable estimates, not an exact Indian tax/brokerage calculation.',
            'Incomplete sessions are excluded from performance and listed explicitly; this can bias aggregate results.',
            'Capital filter uses theoretical expiry loss only; historical margin availability is not simulated.'])
    return add_entry_greeks(dataset,output)


def compare_strikes(dataset, request, progress=lambda *a:None, cancelled=lambda:False):
    """Select only on training sessions, report the winner on untouched later sessions."""
    if request.settings.selection_mode=='delta':
        raise ValueError('Point-distance comparison requires point selection mode')
    days=sorted({b.timestamp.date() for b in dataset.spot if request.start_date<=b.timestamp.date()<=request.end_date})
    if len(days)<3:
        raise ValueError('Strike comparison needs at least three sessions; use more data for meaningful validation')
    split=max(1,min(len(days)-1,int(len(days)*.7)))
    training_end=days[split-1]; validation_start=days[split]
    candidates=[]
    near_values=sorted({max(50,request.settings.near_distance-50),request.settings.near_distance,request.settings.near_distance+50})
    far_values=sorted({max(50,request.settings.far_distance-100),request.settings.far_distance,request.settings.far_distance+100})
    grid=[(near,far) for near in near_values for far in far_values if near<=far<=5000 and near<=3000]
    for n,(near,far) in enumerate(grid):
        if cancelled(): raise ValueError('Strike comparison cancelled')
        progress(n+1,len(grid)+1,f'Training: near {near}, far {far}')
        settings=request.settings.model_copy(update={'near_distance':near,'far_distance':far})
        trial=request.model_copy(update={'end_date':training_end,'settings':settings})
        result=run_backtest(dataset,trial,cancelled=cancelled)
        m=result['metrics']
        candidates.append(dict(near=near,far=far,eligible=m['incomplete']==0 and m['trades']>0,**m))
    eligible=[c for c in candidates if c['eligible']]
    if not eligible:
        raise ValueError('No candidate has complete training coverage and at least one trade; import more fixed-strike premiums')
    winner=max(eligible,key=lambda c:(c['net_pnl'],-c['max_drawdown']))
    settings=request.settings.model_copy(update={'near_distance':winner['near'],'far_distance':winner['far']})
    progress(len(grid)+1,len(grid)+1,'Evaluating training winner on later sessions')
    result=run_backtest(dataset,request.model_copy(update={'start_date':validation_start,'settings':settings}),cancelled=cancelled)
    result['comparison']=dict(training_start=days[0].isoformat(),training_end=training_end.isoformat(),
        validation_start=validation_start.isoformat(),validation_end=days[-1].isoformat(),winner=winner,candidates=candidates,
        selection='Highest training net P&L among complete candidates with trades; lower drawdown breaks ties.',
        note='No live settings are changed. A small holdout is not proof of future profitability. Repeatedly tuning against this holdout compromises its independence.')
    return result
