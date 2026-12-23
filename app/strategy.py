"""Pure shared selection, risk and cash accounting; no network or orders."""
from datetime import timedelta
from math import ceil, floor

from .models import Settings


def previous_candle(daily, session):
    return previous_candles(daily,session,1)[-1]


def previous_candles(daily, session, count=2):
    """Completed daily references, oldest first; never include the session candle."""
    if count<1:raise ValueError('Daily candle count must be positive')
    prior = sorted((b for b in daily if b.timestamp.date() < session), key=lambda b: b.timestamp)
    if not prior:
        raise ValueError('Previous completed Nifty daily candle is missing')
    bar = prior[-1]
    # Refuse silently stale histories; holidays up to seven calendar days are allowed.
    if session - bar.timestamp.date() > timedelta(days=7):
        raise ValueError('Previous daily history is stale')
    if len(prior)<count:
        raise ValueError(f'Need {count} completed Nifty daily candles before the session')
    selected=prior[-count:]
    if len({b.timestamp.date() for b in selected})!=count:
        raise ValueError('Duplicate Nifty daily reference dates')
    return selected


def bias_from(bar):
    return 'bullish' if bar.close > bar.open else 'bearish' if bar.close < bar.open else 'skip'


def strikes(spot, bias, settings: Settings):
    if bias not in ('bullish', 'bearish'):
        return []
    if settings.strategy=='credit_spread':
        if bias=='bullish':
            short=floor((spot-settings.near_distance)/50)*50
            if short-settings.wing_width<=0: raise ValueError('Invalid spot or strike distances')
            return [dict(role='put_hedge',option_type='PE',strike=short-settings.wing_width,side=1),
                    dict(role='short_put',option_type='PE',strike=short,side=-1)]
        short=ceil((spot+settings.near_distance)/50)*50
        return [dict(role='call_hedge',option_type='CE',strike=short+settings.wing_width,side=1),
                dict(role='short_call',option_type='CE',strike=short,side=-1)]
    put_distance, call_distance = ((settings.near_distance, settings.far_distance)
                                   if bias == 'bullish' else (settings.far_distance, settings.near_distance))
    short_put = floor((spot - put_distance) / 50) * 50
    short_call = ceil((spot + call_distance) / 50) * 50
    if short_put - settings.wing_width <= 0:
        raise ValueError('Invalid spot or strike distances')
    return [
        dict(role='put_hedge', option_type='PE', strike=short_put-settings.wing_width, side=1),
        dict(role='call_hedge', option_type='CE', strike=short_call+settings.wing_width, side=1),
        dict(role='short_put', option_type='PE', strike=short_put, side=-1),
        dict(role='short_call', option_type='CE', strike=short_call, side=-1),
    ]


def trading_cost(price, quantity, settings, *, order=True):
    return (settings.fee_per_order if order else 0) + abs(price * quantity) * settings.turnover_cost_bps / 10000


def fill_price(price, buy, settings):
    return max(0.01, price + (settings.slippage_points if buy else -settings.slippage_points))


def exit_reason(pnl, credit_cash, settings):
    if pnl <= -settings.max_daily_loss:
        return 'daily_loss'
    if pnl <= -credit_cash * settings.stop_loss_pct / 100:
        return 'stop_loss'
    if pnl >= credit_cash * settings.profit_target_pct / 100:
        return 'profit_target'
    return None


def payoff_summary(legs, prices, quantity):
    credit = -sum(leg['side'] * prices[leg['role']] for leg in legs)
    widths=[];lower=None;upper=None
    for kind in {l['option_type'] for l in legs}:
        short=[l for l in legs if l['option_type']==kind and l['side']==-1]
        hedge=[l for l in legs if l['option_type']==kind and l['side']==1]
        if len(short)!=1 or len(hedge)!=1: raise ValueError('Each credit spread requires one short and one protective hedge')
        width=short[0]['strike']-hedge[0]['strike'] if kind=='PE' else hedge[0]['strike']-short[0]['strike']
        if width<=0: raise ValueError('Protective hedge must be outside the short strike')
        widths.append(width)
        if kind=='PE':lower=short[0]['strike']-credit
        else:upper=short[0]['strike']+credit
    width=max(widths)
    return dict(credit_points=credit, credit_cash=credit*quantity,
                expiry_max_loss=(width-credit)*quantity,
                lower_breakeven=lower, upper_breakeven=upper)
