"""Nifty buying exits. All candle timestamps are IST start times."""
from datetime import datetime, timedelta
from decimal import Decimal

from .models import Bar
from .price_action import MissingPatternData

MINUTE=timedelta(minutes=1)
THREE=3*MINUTE
GAP_RETRACEMENTS={'gap_retracement_bullish','gap_retracement_bearish'}
GAP_SECONDS={'gap_second_bullish','gap_second_bearish'}
GAP_ANCHORS={'gap_anchor_bullish','gap_anchor_bearish'}
SETUP_EXTREMES=GAP_RETRACEMENTS | GAP_SECONDS | GAP_ANCHORS | {
    'sweep_bullish','sweep_bearish','early_low_rejection','early_high_rejection'}


class InvalidStop(ValueError):
    """A complete signal with no usable protective level."""


def latest_swing(spot, known, direction):
    """Strict 2-left / 2-right Nifty pivot confirmed by the signal close."""
    start=known.replace(hour=9,minute=15,second=0,microsecond=0)
    stamp=known-MINUTE
    window=[]
    while stamp>=start:
        if stamp not in spot:
            raise MissingPatternData(f'Missing Nifty swing minute {stamp:%H:%M}')
        window.append(spot[stamp])
        if len(window)==5:
            pivot=window[2]
            others=window[:2]+window[3:]
            if (all(pivot.low<b.low for b in others) if direction==1
                    else all(pivot.high>b.high for b in others)):
                return pivot
            window.pop(0)
        stamp-=MINUTE
    raise InvalidStop('No confirmed Nifty swing before this entry')


def needs_premium_swing(s):
    return s.stop_mode=='swing_premium'


def position_size(plan,premium,lot_size,s,audit=None):
    """Size every order from its active premium SL, before fees and slippage."""
    if not isinstance(lot_size,int) or lot_size<=0:raise InvalidStop('Invalid contract lot size')
    if plan.get('initial_stop_basis')!='premium':raise InvalidStop('A premium stop is required')
    price=Decimal(str(premium))
    stop=Decimal(str(plan['initial_stop']))
    if not price.is_finite() or not stop.is_finite() or not 0<stop<price:
        raise InvalidStop('Premium stop must be positive and below entry to size the trade')
    distance=price-stop
    per_lot=distance*lot_size
    risk_lots=int(Decimal(str(s.risk_per_trade))//per_lot)
    budget_lots=int(Decimal(str(s.option_premium_budget))//(price*lot_size))
    if audit is not None and (risk_lots<1 or budget_lots<1):
        audit['rejected_size']=dict(premium=premium,stop=float(stop),lot_size=lot_size,
            risk_per_lot=float(per_lot),risk_budget=s.risk_per_trade,
            swing_time=plan.get('swing_time'),option_low=plan.get('swing_option_low'))
    if risk_lots<1:raise InvalidStop(f'One lot risks INR {per_lot:.2f}, above the per-trade budget')
    if budget_lots<1:raise InvalidStop('Premium budget cannot fund one Nifty option lot')
    limits={'risk':risk_lots,'premium budget':budget_lots,'50 lot cap':50}
    if s.sizing_mode=='manual':limits['lot cap']=s.option_lots
    limit=min(limits,key=limits.get)
    lots=limits[limit]
    return dict(sizing_mode=s.sizing_mode,lot_size=lot_size,lots=lots,quantity=lots*lot_size,
                sizing_stop=float(stop),sizing_estimate=False,unit_risk=float(distance),
                risk_per_lot=float(per_lot),planned_risk=float(per_lot*lots),risk_budget=s.risk_per_trade,
                sizing_limit=limit,risk_lots=risk_lots)


def sweep_extreme(spot,known,direction,audit):
    """A spot reversal confirms its own extreme without waiting for a later pivot."""
    if not audit:return None
    if audit.get('special_rule') in ('gap_down_green_low_break','pdl_breakdown'):
        return _spot_extreme(spot,known.replace(hour=9,minute=15,second=0,microsecond=0),known,direction)
    if audit.get('entry_setup')=='nifty_stop_reentry':
        # Only the latest opposite candle and the move that broke its level
        # belong to this reversal. Never carry a pivot over from the first trade.
        opposite=audit.get('opposite') or {}
        if not opposite.get('timestamp'):
            raise MissingPatternData('Missing opposite Nifty candle for re-entry')
        start=datetime.fromisoformat(opposite['timestamp'])
        if start>=known-MINUTE:
            raise MissingPatternData('Opposite Nifty candle must precede the re-entry confirmation')
        return _spot_extreme(spot,start,known,direction)
    if audit.get('entry_setup') not in SETUP_EXTREMES:
        return None
    if audit['entry_setup']=='early_high_rejection':
        # The rejection confirms the PDH sweep. No later pivot bars are needed.
        if (direction!=-1 or not audit.get('sweep_candle')
                or audit.get('confirmation_candle')!=(known-MINUTE).isoformat()):
            raise MissingPatternData('Invalid previous-day high rejection window')
        return _spot_extreme(spot,datetime.fromisoformat(audit['sweep_candle']),known,direction)
    if audit['entry_setup']=='early_low_rejection':
        if direction!=1 or audit.get('retest_rule')!='first_minute_sweep_to_first_green':return None
        opening=known.replace(hour=9,minute=15,second=0,microsecond=0)
        signal=known-MINUTE
        if (audit.get('retest_candle')!=opening.isoformat() or not opening<known<=opening+5*MINUTE
                or audit.get('confirmation_candle')!=signal.isoformat()):
            raise MissingPatternData('Invalid opening liquidity sweep window')
        # The sweep activates the setup. Only the closed green confirmation
        # minute supplies the matching option low, never the fill minute.
        candle=spot.get(signal)
        if candle is None or candle.timestamp!=signal or candle.close<=candle.open:
            raise MissingPatternData(f'Missing green Nifty confirmation at {signal:%H:%M}')
        return candle
    if audit['entry_setup'] in GAP_SECONDS:
        if audit.get('retest_rule')!='second_candle_50_60_percent':return None
        stamp=known-MINUTE
        if (stamp!=stamp.replace(hour=9,minute=16,second=0,microsecond=0) or audit.get('retest_candle')!=stamp.isoformat()
                or audit.get('confirmation_candle')!=stamp.isoformat()):
            raise MissingPatternData('Invalid second-candle retracement time')
    reference='sweep_candle' if audit.get('single_sweep_entry') or audit.get('round_entry') else 'retest_candle'
    if not audit.get(reference):
        raise MissingPatternData('Missing Nifty retest time for the premium stop')
    return _spot_extreme(spot,datetime.fromisoformat(audit[reference]),known,direction)


def _spot_extreme(spot,start,known,direction):
    """Inclusive first minute through the last completed minute before entry."""
    if not known.replace(hour=9,minute=15,second=0,microsecond=0)<=start<known or start.second or start.microsecond:
        raise MissingPatternData('Invalid Nifty setup time for the premium stop')
    # Walk backwards so equal extremes use the latest completed minute.
    stamp=known-MINUTE
    extreme=None
    while stamp>=start:
        bar=spot.get(stamp)
        if bar is None or bar.timestamp!=stamp:
            raise MissingPatternData(f'Missing Nifty setup minute {stamp:%H:%M}')
        if extreme is None or (bar.low<extreme.low if direction==1 else bar.high>extreme.high):
            extreme=bar
        stamp-=MINUTE
    return extreme


def initial_plan(spot_entry,premium,direction,s,known,spot,option_at,audit=None):
    info={}
    if needs_premium_swing(s):
        sweep=sweep_extreme(spot,known,direction,audit)
        pivot=sweep or latest_swing(spot,known,direction)
        level=pivot.low if direction==1 else pivot.high
        source='confirmed_pivot'
        if sweep:
            if audit['entry_setup']=='nifty_stop_reentry':source='spot_reversal'
            elif audit.get('round_sweep_entry'):source='round_extreme'
            elif audit.get('round_entry'):source='round_sweep'
            elif audit.get('single_sweep_entry'):source='single_sweep'
            elif audit.get('special_rule') in ('gap_down_green_low_break','pdl_breakdown'):source='session_high'
            elif audit['entry_setup']=='early_high_rejection':source='pdh_sweep'
            elif audit['entry_setup']=='early_low_rejection':source='opening_two_low_sweep'
            elif audit['entry_setup'] in GAP_SECONDS:source='gap_second_retracement'
            elif audit['entry_setup'] in GAP_ANCHORS:source='gap_anchor_retest'
            elif audit['entry_setup'] in GAP_RETRACEMENTS:source='gap_retracement'
            else:source='setup_sweep'
        info.update(swing_time=pivot.timestamp.isoformat(),swing_level=level,
                    swing_source=source,
                    swing_known_at=(known if sweep else pivot.timestamp+3*MINUTE).isoformat())
        if source=='opening_two_low_sweep':
            info['stop_reference']='first_green_confirmation'
        option=option_at(pivot.timestamp)
        if option is None or option.timestamp!=pivot.timestamp:
            raise MissingPatternData(f'Missing selected option at Nifty swing {pivot.timestamp:%H:%M}')
        stop=round(option.low-s.swing_buffer,6)
        info.update(swing_option_low=option.low,swing_buffer=s.swing_buffer,sizing_swing_stop=stop)
    elif s.stop_mode=='premium':
        stop=float(Decimal(str(premium))-Decimal(str(s.stop_points)))
    else:
        raise InvalidStop('A premium stop is required')
    target=round(spot_entry+direction*s.target_points,6)
    if not 0<stop<premium or target<=0:
        raise InvalidStop('Initial premium stop must be positive and below the entry premium')
    return dict(info,initial_stop=stop,initial_stop_basis='premium',stop=stop,stop_basis='premium',
                exit_direction=direction,exit_basis='premium',target_basis='spot',target=target,
                cost_sl_active=False,trail_active=False)


def paid_premium(t):
    return t['entry_value']/t['entry_qty'] if t.get('entry_qty') else t['entry']


def sync_fill_stop(t,s):
    """An order limit is not the cost of a live partial fill."""
    if t.get('entry_qty') and s.stop_mode=='premium':
        t['initial_stop']=round(paid_premium(t)-s.stop_points,6)
        if not t['cost_sl_active']:t['stop']=t['initial_stop']
    if t.get('entry_qty') and 'sizing_stop' in t:
        # Keep the submitted size fixed, report the stop and risk on filled units.
        distance=paid_premium(t)-t['initial_stop']
        t.update(sizing_stop=t['initial_stop'],unit_risk=distance,
                 risk_per_lot=distance*t['lot_size'],filled_risk=distance*t['entry_qty'])
    if t.get('cost_sl_active'):t['stop']=paid_premium(t)


def activate(t,s,favourable_spot,when):
    if favourable_spot is None:return
    move=round((favourable_spot-t['underlying_entry'])*t['exit_direction'],6)
    if s.cost_trigger_points and not t.get('cost_sl_active') and move>=s.cost_trigger_points:
        t.update(cost_sl_active=True,cost_sl_activated_at=when.isoformat(),
                 stop_basis='premium',stop=paid_premium(t))
    if s.trail_trigger_points and not t.get('trail_active') and move>=s.trail_trigger_points:
        t.update(trail_active=True,trail_activated_at=when.isoformat())


def stop_hit(t,premium):
    return premium is not None and premium<=t['stop']


def stop_reason(t,gap=False):
    return ('cost_sl' if t.get('cost_sl_active') else 'stop')+('_gap' if gap else '')


def three_minute(spot,start):
    if start.second or start.microsecond or (start.hour*60+start.minute-555)%3:
        raise ValueError('Expected a three-minute boundary from 09:15 IST')
    rows=[spot.get(start+i*MINUTE) for i in range(3)]
    if any(b is None for b in rows):
        raise MissingPatternData(f'Incomplete Nifty 3-minute candle at {start:%H:%M}')
    return Bar(timestamp=start,open=rows[0].open,high=max(b.high for b in rows),
               low=min(b.low for b in rows),close=rows[-1].close,volume=sum(b.volume for b in rows))


def check_reversal(t,spot,asof):
    """Consume only completed buckets, never replace the last opposite candle with a doji."""
    if not t.get('trail_active'):return False
    activated=datetime.fromisoformat(t['trail_activated_at'])
    opening=activated.replace(hour=9,minute=15,second=0,microsecond=0)
    cursor=datetime.fromisoformat(t['trail_checked_until']) if t.get('trail_checked_until') else opening
    bull=t['exit_direction']==1
    while cursor+THREE<=asof:
        candle=three_minute(spot,cursor)
        cursor+=THREE
        t['trail_checked_until']=cursor.isoformat()
        if (candle.close>candle.open if bull else candle.close<candle.open):
            t['trail_reference']=candle.model_dump(mode='json')
            t['trail_level']=candle.low if bull else candle.high
        elif candle.close!=candle.open and cursor>=activated and t.get('trail_reference'):
            if (candle.close<t['trail_level'] if bull else candle.close>t['trail_level']):
                t.update(trail_candle=candle.model_dump(mode='json'),trail_exit_known=cursor.isoformat())
                return True
    return False
