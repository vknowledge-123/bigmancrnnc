"""Nifty index option purchases. Signals are shared with the Nifty 50 cash engine."""
from datetime import datetime, time, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Literal

from pydantic import Field, model_validator
from .models import Model, IST
from .jobs import replay_cpu
from .nifty_bias import first_entry, index_bias
from .nifty_buy_risk import InvalidStop, latest_swing, needs_premium_swing, sweep_extreme
from .stock_models import StockSettings
from .stock_forced_entry import signal as forced_signal
from .stock_reentry import confirmation, window


class ExitControls(Model):
    sizing_mode: Literal['risk','manual'] = 'risk'
    stop_mode: Literal['premium','swing_premium'] = 'swing_premium'
    swing_buffer: float = Field(2, ge=0, le=500)
    cost_trigger_points: float = Field(40, ge=0, le=5000)
    trail_trigger_points: float = Field(60, ge=0, le=5000)

    @model_validator(mode='after')
    def trigger_order(self):
        if self.trail_trigger_points and self.trail_trigger_points<=self.cost_trigger_points:
            raise ValueError('The three-minute trigger must follow the cost stop trigger, or be zero to disable')
        return self


class BuyControls(ExitControls):
    target_points: float = Field(150, gt=0, le=5000)
    stop_points: float = Field(30, gt=0, le=5000)
    option_lots: int = Field(1, ge=1, le=50)
    risk_per_trade: float = Field(3000, gt=0, le=1000000)
    option_premium_budget: float = Field(26000, gt=0, le=10000000)
    daily_loss_limit: float = Field(3000, gt=0, le=1000000)
    max_spread_bps: float = Field(100, gt=0, le=500)
    live_direction: Literal['auto','bullish','bearish'] = 'auto'
    backtest_direction: Literal['auto','bullish','bearish'] = 'auto'
    backtest_entry_time: str = Field('10:00',pattern=r'^([01]\d|2[0-3]):[0-5]\d$')


class BuySettings(StockSettings,ExitControls):
    premium_risk_version: Literal[1] = 1
    engine: Literal['nifty_buy'] = 'nifty_buy'
    risk_per_trade: float = Field(3000, gt=0, le=1000000)
    option_premium_budget: float = Field(26000, gt=0, le=10000000)
    target_points: float = Field(gt=0)
    stop_points: float = Field(gt=0)

    def same_stock_reentry(self):
        return True


def snapshot(cash, controls):
    values = cash.model_dump()
    values.update(controls.model_dump())
    values.update(engine='nifty_buy', entry_trigger='nifty_signal', cost_sl_enabled=False,
                  nifty_cost_sl_enabled=False, sector_sync_enabled=False, max_stock_match_enabled=False,
                  sector_filter_version=0, opening_gap_filter_version=0, reentry_rule_version=1)
    return BuySettings.model_validate(values)


STRIKE_STEP = 100


def option_key(spot, bias):
    """Nearest full hundred strictly below the signal close for CE, above for PE."""
    if bias not in ('bullish','bearish') or not spot > 0:
        raise ValueError('A directional Nifty confirmation and valid spot are required')
    call = bias=='bullish'
    # Step inward from the other side. At an exact hundred this skips the ATM strike.
    rounding = ROUND_CEILING if call else ROUND_FLOOR
    reference = (Decimal(str(spot))/STRIKE_STEP).to_integral_value(rounding=rounding)
    strike = (int(reference) + (-1 if call else 1))*STRIKE_STEP
    if strike<=0:raise ValueError('No positive in-the-money Nifty strike ending in 00')
    return strike,'CE' if call else 'PE'


def reject_reentry(session, audit, reason):
    """Start a new opposite-candle pair after this rejected confirmation."""
    strike,kind=option_key(audit['candle']['close'],audit['bias'])
    session.setdefault('reentry_rejections',[]).append(dict(
        signal_time=audit['signal_time'],entry_not_before=audit['entry_not_before'],
        reentry_deadline=audit['reentry_deadline'],strike=strike,option_type=kind,reason=reason))
    return datetime.fromisoformat(audit['signal_time'])


def reject_initial(session,audit,reason,s):
    """Record a pre-order risk rejection. Only other enabled setups may replace it."""
    key=audit.get('entry_setup')
    if not key or key not in s.enabled_entry_setups():return False
    rejected=session.setdefault('entry_rejections',[])
    strike,kind=option_key(audit['confirmation_close'],audit['bias'])
    rejected.append(dict(setup=key,signal_time=audit['signal_time'],reason=reason,
                         strike=strike,option_type=kind,size=audit.get('rejected_size'),
                         gap_invalidation=audit.get('gap_invalidation')))
    return bool(set(s.enabled_entry_setups())-{row['setup'] for row in rejected})


def virtual_premium(reversal,s,lookup):
    """Display only. No option price can activate a second Nifty spot sweep."""
    strike,kind=option_key(reversal['close'],reversal['bias'])
    stamp=datetime.fromisoformat(reversal['spot_time'])
    result=dict(strike=strike,option_type=kind,buffer=s.swing_buffer)
    try:
        expiry,bar=lookup(stamp,strike,kind)
    except (ValueError,RuntimeError):
        return result
    if bar is not None and bar.timestamp==stamp:
        result.update(expiry=str(expiry),low=bar.low,stop=round(bar.low-s.swing_buffer,6))
    return result


def signal_for(spot, daily, day, s, trades, asof, *, manual=None, paper=False, live=False,
               previous=None, scan_start=None, bias_info=None, futures=None,
               resume_after=None, rejected_setups=(),gap_range=None,scan_cache=None):
    cutoff = datetime.combine(day,time.fromisoformat(s.nifty.exit_time),IST)
    if trades:
        deadline, blocked = window(trades,s,asof if paper or live else None)
        if blocked:
            return None,dict(stage='finished',reason=blocked)
        deadline = min(deadline,cutoff)
        first = trades[0]
        after = datetime.fromisoformat(first['exit_time'])
        if scan_start:after=max(after,scan_start)
        known, audit = confirmation(spot,day,first['bias'],after,deadline,s,asof)
        if not known:
            return None,dict(stage='waiting_reentry' if asof<deadline else 'finished',
                             reason='No fresh Nifty reversal after the stop within the re-entry window')
        return known,dict(audit,stage='confirmed',bias=first['bias'],entry_setup='nifty_stop_reentry',
                          signal_time=known.isoformat())
    direction = s.live_direction if paper or live else s.backtest_direction
    if direction!='auto':
        known = manual or datetime.combine(day,time.fromisoformat(s.backtest_entry_time),IST)
        if known>asof:return None,dict(stage='waiting',reason='Waiting for first completed minute')
        return forced_signal(known,direction,'live_arm' if live else 'paper_arm' if paper else 'backtest_schedule')
    start = scan_start or datetime.combine(day,time.fromisoformat(s.nifty.entry_time),IST)
    info=bias_info or index_bias(daily,day,s,futures)
    allowed=[k for k in s.enabled_entry_setups() if k not in rejected_setups]
    skipped=[]
    while True:
        known,audit=replay_cpu(first_entry,spot,daily,day,s.nifty,asof=min(asof,cutoff),scan_start=start,
            opening_setups=s.opening_setups_version==1,allowed_setups=allowed,
            early_low_version=s.early_low_rule_version,previous_minutes=previous,
            early_low_trend_rule=s.early_low_trend_rule,bias_info=info,
            round_entry=s.use_index_rules(),resume_after=resume_after,scan_cache=scan_cache,gap_range=None if live or paper else gap_range)
        if not known or not needs_premium_swing(s):break
        # Reject only a setup lacking a valid stop reference. Another setup may
        # already have its own retest and confirmation, even on the same minute.
        direction=1 if audit['bias']=='bullish' else -1
        closed={b.timestamp:b for b in spot if b.timestamp<known}
        if sweep_extreme(closed,known,direction,audit) is not None:break
        try:
            latest_swing(closed,known,direction)
            break
        except InvalidStop as exc:
            key=audit['entry_setup']
            skipped.append(dict(setup=key,signal_time=known.isoformat(),reason=str(exc)))
            allowed.remove(key)
            if not allowed:
                known=None
                audit=dict(stage='finished',daily_bias=info,bias=info['bias'],reason=str(exc))
                break
    if skipped:
        audit['skipped_opening_signal']=skipped[0]
        audit['skipped_setups']=skipped
        if not known and allowed:
            audit['reason']=skipped[-1]['reason']+'. '+audit['reason']
    if (known and audit.get('entry_setup')=='early_low_rejection'
            and audit.get('retest_rule')=='first_minute_sweep_to_first_green'):
        # Give the first-minute sweep priority even when a 100-point gap
        # or a prior-low touch also qualified. No later pivot is needed.
        if audit['activation_reason']!='first_minute_sweeps_latest_two_prior_lows':
            audit['also_qualified']=audit['activation_reason']
        audit.update(activation_reason='first_minute_sweeps_latest_two_prior_lows',
                     activation_rule='green_day_net_rise_first_minute_two_low_sweep',
                     sweep_required=True,sweep_level=None)
    return known,audit


def spot_chart_signal(spot, daily, day, settings, until, previous, info, *, cache=None, gap_range=None):
    """Chart-only scan. Include the final close, without changing the trading window."""
    close = datetime.combine(day, time(15, 30), IST)
    window = settings.nifty.model_copy(update=dict(entry_time='09:16', exit_time='15:31'))
    chart = settings.model_copy(update=dict(nifty=window, stop_mode='premium', backtest_direction='auto'))
    return signal_for(spot, daily, day, chart, [], min(close, until), previous=previous,
                      bias_info=info, scan_cache=cache, gap_range=gap_range)


def signal_close(spot, known):
    rows=[b for b in spot if b.timestamp==known-timedelta(minutes=1)]
    if len(rows)!=1:
        from .price_action import MissingPatternData
        raise MissingPatternData(f'Missing or ambiguous completed Nifty signal candle before {known:%H:%M}')
    return rows[0].close
