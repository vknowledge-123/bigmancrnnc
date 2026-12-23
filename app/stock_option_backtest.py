"""Option premium P&L with underlying-stock SL/target/cost-SL triggers."""
from datetime import datetime,time,timedelta
from .models import Bar,IST
from .stock_strategy import protection_levels,fill,cost,holding_deadline
from .stock_options import premium_plan
from .stock_nifty_stop import reference,historical_trigger


def simulate_option_trade(context,selected,confirmation,known,bias,s,realized=0):
    if 'option_provider' not in context:raise ValueError('Stock-option contract history provider unavailable')
    contract,rows=context['option_provider'](selected,confirmation['candle']['close'],known,bias)
    option_index={b.timestamp:b for b in rows};stock_index={b.timestamp:b for b in context['stocks'][selected['symbol']]}
    if known not in stock_index or known not in option_index:raise ValueError('Missing stock-option entry-minute candles')
    direction=1 if bias=='bullish' else -1;underlying_entry=stock_index[known].open
    entry=fill(option_index[known].open,1,s);plan=premium_plan(entry,contract,s)
    plan.update(protection_levels(underlying_entry,direction,Bar.model_validate(confirmation['candle']),selected['tick_size'],s))
    plan['nifty_entry']=reference(context,known,s);qty=plan['quantity'];fee_in=cost(entry,qty,s)
    deadline=holding_deadline(known+timedelta(seconds=1),s);cutoff=datetime.combine(known.date(),time.fromisoformat(s.nifty.exit_time),IST)
    stamp=known;pending=None;path=[]
    while stamp<=cutoff:
        if stamp not in stock_index or stamp not in option_index:raise ValueError('Missing fixed stock-option/underlying candle: '+stamp.isoformat())
        bar=stock_index[stamp];premium=option_index[stamp];observed=stamp+timedelta(minutes=1);reason=None;use_open=False
        if stamp>=cutoff:reason='square_off';observed=stamp;use_open=True
        elif pending:reason=pending;observed=stamp;use_open=True
        elif deadline and stamp>=deadline.replace(second=0,microsecond=0):reason='max_holding_time';observed=deadline;use_open=True
        elif direction*(bar.open-plan['stop'])<=0:reason='cost_sl_gap' if plan['cost_sl_active'] else 'stop_gap';observed=stamp;use_open=True
        elif (bar.low<=plan['stop'] if direction==1 else bar.high>=plan['stop']):reason='cost_sl' if plan['cost_sl_active'] else 'stop'
        if not reason:
            nifty_hit=historical_trigger(context,stamp,plan['nifty_entry'],direction,s)
            stock_hit=s.cost_sl_enabled and direction*(plan['cost_sl_trigger']-plan['target'])<0 and direction*((bar.high if direction==1 else bar.low)-plan['cost_sl_trigger'])>=0
            if not plan['cost_sl_active'] and (nifty_hit or stock_hit):
                plan.update(stop=plan['cost_sl_stop'],cost_sl_active=True,cost_sl_activated_at=observed.isoformat(),cost_sl_trigger_bar=stamp.isoformat(),cost_sl_source='nifty_points' if nifty_hit else 'stock_r_multiple')
                if (bar.low<=plan['stop'] if direction==1 else bar.high>=plan['stop']):reason='cost_sl';plan['cost_sl_ambiguous_bar']=True
            if not reason and (bar.high>=plan['target'] if direction==1 else bar.low<=plan['target']):reason='target'
        # We cannot infer the option price at a stock's intraminute threshold.
        # Close-mark replay is explicit; never price options at stock SL values.
        exit_price=fill(premium.open if use_open else premium.close,-1,s)
        fees=fee_in+cost(exit_price,qty,s);gross=(exit_price-entry)*qty;pnl=gross-fees
        path.append(dict(time=observed.isoformat(),bar_time=stamp.isoformat(),kind='exit' if reason else 'minute_close',pnl=round(pnl,2),gross_pnl=round(gross,2),fees=round(fees,2),stop=plan['stop'],cost_sl_active=plan['cost_sl_active'],underlying_close=bar.close,option_close=premium.close))
        if reason:
            trade=dict(selected);trade.update(contract);trade.update(plan)
            trade.update(side=1,bias=bias,underlying_side=direction,underlying_entry=underlying_entry,underlying_tick_size=selected['tick_size'],
                entry=entry,entry_time=(known+timedelta(seconds=1)).isoformat(),entry_price_bar_time=known.isoformat(),entry_fill_model='option_minute_open_proxy',
                exit=exit_price,exit_time=observed.isoformat(),exit_price_bar_time=stamp.isoformat(),exit_time_model='option_minute_open_proxy' if use_open else 'option_minute_close_at_underlying_exit',
                holding_deadline=deadline.isoformat() if deadline else None,reason=reason,pnl=round(pnl,2),gross_pnl=round(gross,2),fees=round(fees,2),stock_confirmation=confirmation,intraday_curve=path)
            return trade
        if realized+pnl<=-s.daily_loss_limit:pending='daily_loss'
        stamp+=timedelta(minutes=1)
    raise ValueError('No stock-option exit candle available')
