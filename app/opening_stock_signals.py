"""Causal one-minute opening setups for Nifty-triggered stock entries."""
from datetime import datetime,timedelta
from math import isfinite

from .price_action import MissingPatternData


def is_gap_retracement(audit):
    return bool(audit and audit.get('special_rule')!='gap_down_green_low_break' and audit.get('entry_setup') in ('gap_retracement_bullish','gap_retracement_bearish'))


def _breach(bull,level,price,stamp):
    if price is None or not isfinite(price) or price<=0:
        raise MissingPatternData('Missing Nifty price for gap retracement')
    if (price>=level if bull else price<=level):return None
    side='low' if bull else 'high'
    return dict(time=stamp.isoformat(),level=level,price=price,side=side,
                reason=f'Gap retracement cancelled for the day. Nifty {price:,.2f} broke the 09:15 {side} of {level:,.2f} at {stamp:%H:%M} IST.')


def gap_rejection(audit,when,*,rows=None,price=None):
    """Check completed minutes while waiting, then only the entry open or fresh quote."""
    if not is_gap_retracement(audit):return None
    if audit.get('gap_invalidation'):return audit['gap_invalidation']['reason']
    bull=audit['bias']=='bullish'
    level=audit['anchor_candle']['low' if bull else 'high']
    if rows is not None:
        stamp=datetime.fromisoformat(audit['signal_time'])
        minute=timedelta(minutes=1)
        if stamp+minute<=when:
            index=rows if isinstance(rows,dict) else {b.timestamp:b for b in rows}
        while stamp+minute<=when:
            bar=index.get(stamp)
            if bar is None:raise MissingPatternData(f'Missing Nifty retracement minute at {stamp:%H:%M}')
            breach=_breach(bull,level,bar.low if bull else bar.high,stamp)
            if breach:
                audit['gap_invalidation']=breach
                return breach['reason']
            stamp+=minute
    if rows is None or price is not None:
        breach=_breach(bull,level,price,when)
        if breach:
            audit['gap_invalidation']=breach
            return breach['reason']


class OpeningStockSignals:
    def __init__(self,previous,allowed_setups=None,early_low_version=1,previous_minutes=None,trend_rule='structure',gap_range=None):
        self.gap_range=gap_range
        self.allowed_setups=allowed_setups
        self.previous=previous;self.first=None;self.last=None;self.zone_touch=None
        self.zone=None;self.early_sweep=None;self.green=None
        self.gap_invalidation=None
        self.early_low_sweep=None;self.red=None;self.pdl_break=None
        self.early_low_version=early_low_version;self.prior_context=None;self.long_trigger=None
        self.opening_two_low_sweep=False
        if early_low_version>=2 and self.enabled('early_low_rejection') and previous.close>previous.open:
            from .early_low_context import last_two_hours
            self.prior_context=last_two_hours(previous,previous_minutes or [],trend_rule)

    def update(self,bar,known):
        previous=self.previous;bull=previous.close>previous.open;bear=previous.close<previous.open
        if self.first is None:
            self.first=bar
            # Only the bullish retracement can use a regular-session range.
            self.daily_gap=bull and bar.low>previous.high
            levels=self.gap_range or dict(high=previous.high,low=previous.low)
            self.retrace_gap=bull and bar.low>levels['high']
            width=bar.high-bar.low
            if (self.daily_gap or self.retrace_gap) and width>0:
                self.zone=(bar.high-.6*width,bar.high-.5*width)
        first=self.first;candidate=None
        if self.zone and bar.timestamp>first.timestamp:
            forward=bar.close>bar.open
            opposite=self.last is not None and self.last.close<self.last.open
            immediate=(bar.timestamp==first.timestamp+timedelta(minutes=1) and opposite and forward)
            # A completed opposite-colour candle must visit the pullback zone
            # before a subsequent direction-colour candle confirms.
            second_key='gap_second_bullish';retrace_key='gap_retracement_bullish'
            # Test the wick before accepting a close, even on the confirmation
            # candle. The separate second-candle colour setup is independent.
            if self.retrace_gap and self.enabled(retrace_key) and self.gap_invalidation is None:
                self.gap_invalidation=_breach(True,first.low,bar.low,bar.timestamp)
            touches_zone=bar.low<=self.zone[1] and bar.high>=self.zone[0]
            second=self.daily_gap and immediate and self.enabled(second_key)
            retracement=self.retrace_gap and self.gap_invalidation is None and self.zone_touch is not None and self.enabled(retrace_key)
            if forward and opposite and (second or retracement):
                candidate=self.audit(bar,known,'bullish','gap_first_candle_colour_reversal' if second else 'gap_first_candle_retracement')
                candidate.update(entry_setup=second_key if second else retrace_key,activation_rule='strict_directional_gap',sweep_required=False,
                    activation_reason='first_candle_entirely_above_previous_high',
                    anchor_candle=first.model_dump(mode='json'),retracement_zone_low=self.zone[0],retracement_zone_high=self.zone[1],
                    retracement_measure='First candle full high-low range; 50% to 60%',
                    retracement_required=not second,retest_rule='first_candle_colour_exception' if second else 'first_candle_50_60_percent',
                    retest_candle=self.zone_touch.timestamp.isoformat() if self.zone_touch else None,
                    retest_known_at=(self.zone_touch.timestamp+timedelta(minutes=1)).isoformat() if self.zone_touch else None,
                    opposite_candle=self.last.timestamp.isoformat(),opposite_bar=self.last.model_dump(mode='json'))
                if not second and self.gap_range:
                    candidate.update(gap_reference=self.gap_range, gap_source='regular_minutes',
                        activation_reason='first_candle_above_regular_high')
                # The second-candle exception can also retest and confirm in one minute.
                # Record the completed minute without changing which signals are allowed.
                if second and touches_zone:
                    candidate.update(retest_rule='second_candle_50_60_percent',
                                     retest_candle=bar.timestamp.isoformat(),retest_known_at=known.isoformat())
            backward=bar.close<bar.open
            # Keep the full retracement window even if another candle revisits the zone.
            if self.gap_invalidation is None and self.zone_touch is None and backward and touches_zone:
                self.zone_touch=bar
        # The high rejection has a ten-minute window. Low rejection stays at five.
        # A red candle may touch the level then close below an earlier green low.
        high_deadline=first.timestamp.replace(hour=9,minute=25,second=0,microsecond=0)
        if bear and first.open>previous.low and self.enabled('early_low_breakdown'):
            if self.pdl_break is None and known<=high_deadline and bar.low<previous.low:
                self.pdl_break=bar
        if bear and bar.timestamp>first.timestamp and self.green and bar.close<bar.open and bar.close<self.green.low:
            if self.pdl_break and bar.timestamp>self.pdl_break.timestamp:
                candidate=self.short_break(bar,known,self.pdl_break,'early_low_breakdown')
                candidate['break_deadline']=high_deadline.isoformat()
            elif first.high<previous.low:
                # Keep the existing configuration keys, including the narrow
                # second-minute toggle. Neither can bypass the green-low break.
                if self.enabled('gap_retracement_bearish'):
                    candidate=self.short_break(bar,known,first,'gap_retracement_bearish')
                elif self.enabled('gap_second_bearish') and bar.timestamp==first.timestamp+timedelta(minutes=1):
                    candidate=self.short_break(bar,known,first,'gap_second_bearish')
        # Opening at or above PDH rules out this setup for the entire session.
        eligible_high=self.enabled('early_high_rejection') and bear and first.open<previous.high and known<=high_deadline
        if eligible_high and self.early_sweep is None and bar.high>=previous.high:self.early_sweep=bar
        if eligible_high and self.early_sweep is not None and self.green is not None:
            if bar.close<bar.open and bar.close<self.green.low:
                candidate=self.audit(bar,known,'bearish','early_previous_high_rejection')
                candidate.update(entry_setup='early_high_rejection',activation_rule='previous_high_break_first_ten_minutes',sweep_required=True,
                    activation_reason='previous_red_day_high_touched_or_broken',sweep_candle=self.early_sweep.timestamp.isoformat(),
                    sweep_known_at=(self.early_sweep.timestamp+timedelta(minutes=1)).isoformat(),
                    sweep_level=previous.high,opposite_candle=self.green.timestamp.isoformat(),
                    opposite_bar=self.green.model_dump(mode='json'),confirmation_level=self.green.low,
                    activation_time=(self.early_sweep.timestamp+timedelta(minutes=1)).isoformat(),
                    confirmation_deadline=high_deadline.isoformat(),
                    retest_rule='not_required_for_early_high_rejection')
        # Mirror: a green prior day, an early low touch, then a closed green
        # candle above the latest *earlier* red high. Touch and confirmation
        # may share a candle; the prior red reference may not.
        within_five=known<=first.timestamp+timedelta(minutes=5)
        if bull and within_five and self.early_low_sweep is None and bar.low<=previous.low:self.early_low_sweep=bar
        if self.prior_context and within_five and (self.long_trigger is None or self.early_low_version==2):
            context=self.prior_context
            lows=context['swing_lows']
            # Only the first candle can activate the two-low sweep. Freeze its
            # reference even if a later candle touches the previous daily low.
            swept=len(lows)==2 and first.low<min(x['price'] for x in lows)
            # A gap or previous-low touch can activate the same green candle.
            # Keep the independent sweep fact for the option buyer's stop.
            self.opening_two_low_sweep=self.early_low_version>=3 and swept and context['net_rise']
            if self.early_low_sweep is not None and context['uptrend']:
                self.long_trigger='previous_day_low_touch'
            elif previous.close-first.open>=100 and context['uptrend']:
                self.long_trigger='gap_down_at_least_100_points'
            elif swept and (context['net_rise'] if self.early_low_version>=3 else context['uptrend']):
                self.long_trigger='first_minute_sweeps_latest_two_prior_lows'
        activated=self.early_low_sweep is not None if self.early_low_version==1 else self.long_trigger is not None
        if self.enabled('early_low_rejection') and bull and within_five and activated and (self.early_low_version>=3 or self.red is not None):
            if bar.close>bar.open and (self.early_low_version>=3 or bar.close>self.red.high):
                trigger_bar=self.early_low_sweep or first
                candidate=self.audit(bar,known,'bullish','early_previous_low_rejection')
                candidate.update(entry_setup='early_low_rejection',activation_rule='previous_low_break_first_five_minutes',sweep_required=True,
                    activation_reason='previous_green_day_low_touched_or_broken',sweep_candle=trigger_bar.timestamp.isoformat(),
                    sweep_known_at=(trigger_bar.timestamp+timedelta(minutes=1)).isoformat(),
                    sweep_level=previous.low,opposite_candle=self.red.timestamp.isoformat() if self.red and self.early_low_version<3 else None,
                    opposite_bar=self.red.model_dump(mode='json') if self.red and self.early_low_version<3 else None,confirmation_level=self.red.high if self.red and self.early_low_version<3 else None,
                    activation_time=(trigger_bar.timestamp+timedelta(minutes=1)).isoformat(),
                    confirmation_deadline=(first.timestamp+timedelta(minutes=5)).isoformat(),
                    retest_rule='not_required_for_early_low_rejection')
                if self.early_low_version>=2:
                    trigger_bar=self.early_low_sweep if self.long_trigger=='previous_day_low_touch' else first
                    candidate.update(early_low_rule_version=self.early_low_version,activation_rule='green_day_final_two_hour_uptrend_and_early_long_trigger',
                        activation_reason=self.long_trigger,previous_session_context=self.prior_context,
                        gap_down_points=previous.close-first.open,sweep_required=self.long_trigger!='gap_down_at_least_100_points',
                        sweep_candle=trigger_bar.timestamp.isoformat(),sweep_known_at=(trigger_bar.timestamp+timedelta(minutes=1)).isoformat(),
                        activation_time=(trigger_bar.timestamp+timedelta(minutes=1)).isoformat(),
                        sweep_level=previous.low if self.long_trigger=='previous_day_low_touch' else None,
                        swept_swing_lows=self.prior_context['swing_lows'] if self.long_trigger=='first_minute_sweeps_latest_two_prior_lows' else [])
                if self.early_low_version>=3:
                    if self.opening_two_low_sweep:
                        candidate.update(swept_swing_lows=self.prior_context['swing_lows'],
                            higher_highs_required=False,retest_rule='first_minute_sweep_to_first_green',
                            retest_candle=first.timestamp.isoformat(),retest_known_at=(first.timestamp+timedelta(minutes=1)).isoformat())
                        if self.long_trigger=='first_minute_sweeps_latest_two_prior_lows':
                            candidate['activation_rule']='green_day_net_rise_first_minute_two_low_sweep'
                    candidate.update(initial_rule='first_green_after_activation',special_rule='early_long_first_green',
                        entry_candle_rule='First completed green Nifty candle at or after activation; no red-high breakout required',
                        stock_confirmation_required=False)
        if bar.close>bar.open:self.green=bar
        elif bar.close<bar.open:self.red=bar
        self.last=bar
        return candidate

    def short_break(self,bar,known,trigger,key):
        gap=key!='early_low_breakdown'
        activated=(trigger.timestamp+timedelta(minutes=1)).isoformat()
        audit=self.audit(bar,known,'bearish','gap_down_green_low_break' if gap else 'pdl_breakdown')
        audit.update(entry_setup=key,activation_rule='strict_directional_gap' if gap else 'previous_low_break_first_ten_minutes',
            activation_reason='first_candle_entirely_below_previous_low' if gap else 'open_above_previous_low_then_break',
            anchor_candle=trigger.model_dump(mode='json'),activation_time=activated,initial_confirmed_at=activated,
            sweep_required=not gap,sweep_candle=trigger.timestamp.isoformat() if not gap else None,
            sweep_level=self.previous.low,sweep_known_at=activated if not gap else None,
            opposite_candle=self.green.timestamp.isoformat(),opposite_bar=self.green.model_dump(mode='json'),
            confirmation_level=self.green.low,retracement_required=False,retest_rule='not_required',
            entry_candle_rule='Red close below the latest earlier green low')
        return audit

    def enabled(self,key):
        # The new long setup is opt-in; legacy callers retain their rules.
        return key!='early_low_rejection' if self.allowed_setups is None else key in self.allowed_setups

    def early_low_status(self):
        if not self.enabled('early_low_rejection'):return 'Disabled'
        if self.early_low_version==1:return 'Legacy previous-day-low touch rule'
        if self.previous.close<=self.previous.open:return 'Blocked: previous daily candle is not green'
        if self.early_low_version>=3 and self.long_trigger=='first_minute_sweeps_latest_two_prior_lows':
            return '09:15 swept both prior lows. Waiting for the first green close by 09:20. Higher highs are not required.'
        if not self.prior_context or not self.prior_context['uptrend']:
            if self.early_low_version>=3 and self.prior_context and self.prior_context['net_rise']:
                return '09:15 did not sweep both prior lows. The other early long triggers require rising swing highs.'
            required='higher swing highs/lows' if not self.prior_context or self.prior_context['trend_rule']=='structure' else 'higher swing highs'
            return 'Blocked: previous final two hours did not show net rise and '+required
        if not self.long_trigger:return 'No previous-low touch, 100-point opening gap down or first-candle two-swing sweep by 09:20'
        return 'Activation met: '+self.long_trigger+('; first completed green candle required by 09:20' if self.early_low_version>=3 else '; green close above latest earlier red high required by 09:20')

    def audit(self,bar,known,bias,rule):
        return dict(mode='price_action',stage='confirmed',bias=bias,timeframe_minutes=1,
            special_rule=rule,initial_rule=rule,session_open=self.first.open,
            previous_high=self.previous.high,previous_low=self.previous.low,
            activation_time=(self.first.timestamp+timedelta(minutes=1)).isoformat(),
            pattern_scan_start=self.first.timestamp.isoformat(),initial_confirmed_at=(self.first.timestamp+timedelta(minutes=1)).isoformat(),
            confirmation_candle=bar.timestamp.isoformat(),confirmation_close=bar.close,
            confirming_bar=bar.model_dump(mode='json'),signal_time=known.isoformat(),
            entry_not_before=(known+timedelta(seconds=1)).isoformat())
