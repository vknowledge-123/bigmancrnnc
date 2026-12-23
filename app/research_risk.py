"""Whole-lot research sizing from information known before entry.

The common budget is a conservative planned spread-loss allowance, not broker
margin or a guarantee against execution gaps. Integer lots leave unused budget.
"""
from datetime import timedelta
from .strategy import payoff_summary,fill_price,trading_cost


class RiskBudgetRejected(ValueError):pass


def allowance(legs,prices,quantity,settings,reserve=False):
    summary=payoff_summary(legs,prices,quantity)
    # Conservative close turnover allowance: short can be ITM at loss; use
    # current premium + width for each leg. Fees/slippage are estimates.
    costs=sum(trading_cost(p,quantity,settings)+trading_cost(p+settings.wing_width,quantity,settings)
              for p in prices.values())
    closing_slippage=len(legs)*settings.slippage_points*quantity
    hedge_reserve=0
    if reserve:
        hedge_reserve=(settings.wing_width+2*settings.slippage_points)*quantity+4*settings.fee_per_order
        hedge_reserve+=4*settings.wing_width*quantity*settings.turnover_cost_bps/10000
    return summary['expiry_max_loss']+costs+closing_slippage+hedge_reserve


def size_for_budget(dataset,entry,expiry,legs,lot_size,settings,budget):
    if not budget:return settings.lots,None
    reserve=settings.directional_adjustment or settings.management_mode=='adaptive_v1'
    stamp=entry-timedelta(minutes=1)
    rows={(b.strike,b.option_type):b for b in dataset.options if b.timestamp==stamp and b.expiry==expiry}
    if any((l['strike'],l['option_type']) not in rows for l in legs):
        raise ValueError('Equal-risk sizing needs every selected contract at the previous completed minute')
    prices={l['role']:fill_price(rows[l['strike'],l['option_type']].close,l['side']>0,settings) for l in legs}
    credit=payoff_summary(legs,prices,lot_size)['credit_points']
    if not settings.min_credit<=credit<settings.wing_width:
        raise RiskBudgetRejected('Pre-entry credit outside configured bounds')
    eligible=[n for n in range(1,51) if allowance(legs,prices,n*lot_size,settings,reserve)<=budget]
    if not eligible:raise RiskBudgetRejected('Risk budget cannot fund one whole lot including costs and hedge reserve')
    lots=max(eligible);risk=allowance(legs,prices,lots*lot_size,settings,reserve)
    return lots,dict(budget=budget,lots=lots,planned_loss_allowance=round(risk,2),unused_budget=round(budget-risk,2),
        asof=entry.isoformat(),price_candle=stamp.isoformat(),adjustment_reserved=reserve,
        method='whole_lots_pre_entry_max_loss_plus_estimated_costs_and_adjustment_reserve')
