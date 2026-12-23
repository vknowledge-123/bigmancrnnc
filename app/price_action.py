"""User-defined initial move / retest / confirmation, using closed spot candles."""
from datetime import datetime,time,timedelta
import math

from .models import Bar,IST
from .strategy import bias_from


class MissingPatternData(ValueError):
    pass


ONE_SWEEP_FROM = time(9,45)
ROUND_TOLERANCE = 10


def outside_opening_level(audit,spot):
    """Strict spot comparison with the original 09:15-09:17 range."""
    if audit['bias']=='bullish':
        return spot<audit['opening_range_low']
    return spot>audit['opening_range_high']


def shortcut_rejection(audit,spot):
    """Recheck at the entry proxy or fresh quote, including late stock confirmations."""
    if not audit or not audit.get('single_sweep_entry'):return None
    if spot is None or not math.isfinite(spot) or spot<=0:
        raise MissingPatternData('Missing Nifty entry price for the 09:45 shortcut')
    audit['shortcut_entry_spot']=spot
    if outside_opening_level(audit,spot):return None
    bull=audit['bias']=='bullish'
    level=audit['opening_range_low' if bull else 'opening_range_high']
    return (f"09:45 shortcut skipped. Nifty entry spot {spot:,.2f} must be "
            f"{'below the opening low' if bull else 'above the opening high'} of {level:,.2f}")


def _late_reversal(required, opening, start, end, cutoff, bull, audit, settings):
    """Use a fresh one-minute break, never a continuation of an earlier reversal."""
    minute=timedelta(minutes=1)
    cursor=opening
    opposite=None
    audit.update(stage='waiting_confirmation',timeframe_minutes=1,
                 pattern_scan_start=start.isoformat(),initial_rule='one_sweep_from_0945',
                 retest_rule='no_second_sweep_required',
                 entry_candle_rule='From 09:45 IST, close above the latest red high and below the opening low' if bull
                 else 'From 09:45 IST, close below the latest green low and above the opening high')
    while True:
        if cursor+minute>end:
            end=yield None,dict(audit,reason='Waiting for a fresh one-minute reversal closing '+('below the opening low' if bull else 'above the opening high'))
            continue
        bar=required(cursor)
        known=cursor+minute
        forward=bar.close>bar.open if bull else bar.close<bar.open
        if not forward and bar.open!=bar.close:
            opposite=bar
        elif forward and opposite is not None:
            level=opposite.high if bull else opposite.low
            if (bar.close>level if bull else bar.close<level):
                if cursor>=start and known<cutoff and outside_opening_level(audit,bar.close):
                    audit.update(stage='confirmed',single_sweep_entry=True,
                                 confirmation_candle=cursor.isoformat(),confirmation_close=bar.close,
                                 confirming_bar=bar.model_dump(mode='json'),confirmation_level=level,
                                 opposite_candle=opposite.timestamp.isoformat(),opposite_bar=opposite.model_dump(mode='json'),
                                 signal_time=known.isoformat(),confirmation_close_known=known.isoformat(),
                                 entry_not_before=entry_not_before(known,settings).isoformat())
                    return known,audit
                if cursor>=start and known<cutoff:
                    audit['last_rejected_reversal']=dict(candle=cursor.isoformat(),close=bar.close,
                        opening_level=audit['sweep_level'],required='below' if bull else 'above')
                # A rejected breakout consumes its reference. Require a fresh reversal.
                opposite=None
        cursor+=minute


def entry_not_before(signal,settings):
    """Order submission target; minute history remains indexed by signal time."""
    return signal+timedelta(seconds=1) if settings.entry_confirmation=='price_action' or settings.bias_rule_version==2 or settings.directional_adjustment or settings.management_mode=='adaptive_oi' else signal


class PatternBars:
    """One resumable price-action scan per direction, owned by one session."""
    def __init__(self,index):
        self.index=index
        self.paths={}


def entry_signal(spot_bars,previous,day,settings,asof=None,scan_start=None,bias_override=None,round_entry=False):
    continuous=isinstance(spot_bars,PatternBars)
    paths=spot_bars.paths if continuous else {}
    prior=paths.get(bias_override)
    resume=prior and prior[0]==scan_start
    if resume:
        path=prior[1]
    else:
        bars=spot_bars.index if continuous else {b.timestamp:b for b in spot_bars if b.timestamp.date()==day}
        path=_pattern(bars,previous,day,settings,asof,scan_start,bias_override,round_entry)
        paths[bias_override]=(scan_start,path)
    try:
        return path.send(asof) if resume else next(path)
    except StopIteration as result:
        paths.pop(bias_override,None)
        return result.value


def _pattern(bars,previous,day,settings,asof,scan_start,bias_override,round_entry):
    """Yield waiting snapshots at minute boundaries. Only use bars through end."""
    start=datetime.combine(day,time.fromisoformat(settings.entry_time),IST)
    cutoff=datetime.combine(day,time.fromisoformat(settings.exit_time),IST)
    if settings.entry_confirmation=='none':return start,{'mode':'scheduled','signal_time':start.isoformat()}
    end=min(asof,cutoff) if asof is not None else cutoff
    bias=bias_override or bias_from(previous);bull=bias=='bullish'
    audit=dict(mode='price_action',bias=bias,stage='waiting_initial_move',
        timeframe_minutes=settings.pa_timeframe_minutes,breakout_reference=settings.pa_breakout_reference,
        initial_rule_setting=settings.pa_initial_rule,anchor_rule=settings.pa_anchor,scan_start=start.isoformat(),
        pattern_version=settings.pa_pattern_version)
    if bias=='skip':audit['stage']='doji';return None,audit
    minute=timedelta(minutes=1);period=timedelta(minutes=settings.pa_timeframe_minutes)
    opening=datetime.combine(day,time(9,15),IST)
    audit.update(activation_rule='opening_range_sweep_or_directional_gap',stage='waiting_opening_range')
    def required(stamp):
        if stamp not in bars:
            raise MissingPatternData(f'Missing Nifty minute for price action: {stamp:%Y-%m-%d %H:%M}')
        return bars[stamp]
    while end<opening+minute:
        end=yield None,dict(audit,reason='Waiting for the completed 09:15 Nifty candle')
    first=required(opening)
    gap=first.open>previous.high if bull else first.open<previous.low
    audit.update(session_open=first.open,previous_high=previous.high,previous_low=previous.low,
                 sweep_required=not gap)
    if gap:
        activation=opening+minute
        audit['activation_reason']='bullish_open_above_previous_high' if bull else 'bearish_open_below_previous_low'
    else:
        while end<opening+3*minute:
            end=yield None,dict(audit,reason='Waiting for all three opening minutes to close (09:18 IST)')
        opening_bars=[required(opening+i*minute) for i in range(3)]
        low=min(b.low for b in opening_bars);high=max(b.high for b in opening_bars)
        audit.update(opening_range_low=low,opening_range_high=high,
                     sweep_level=low if bull else high,stage='waiting_sweep')
        stamp=opening+3*minute;activation=None
        while True:
            if stamp+minute>end:
                reason='Opening-range sweep did not occur before square-off' if end>=cutoff else 'Waiting for opening-range low break' if bull else 'Waiting for opening-range high break'
                end=yield None,dict(audit,reason=reason)
                continue
            candle=required(stamp)
            if (candle.low<low if bull else candle.high>high):
                activation=stamp+minute
                audit.update(sweep_candle=stamp.isoformat(),sweep_known_at=activation.isoformat(),
                             sweep_bar=candle.model_dump(mode='json'),
                             activation_reason='opening_low_broken' if bull else 'opening_high_broken')
                break
            stamp+=minute
    # Begin with a new complete pattern candle after activation. The sweep candle
    # cannot also establish the initial move: OHLC cannot establish intrabar order.
    pattern_start=max(start,activation,scan_start or start)
    track_virtual=False
    boundary=datetime.combine(day,ONE_SWEEP_FROM,IST)
    check_extreme=settings.pa_pattern_version==2 and settings.round_sweep_enabled
    round_entry=round_entry or check_extreme
    if (round_entry or settings.pa_pattern_version==2) and not gap:
        level=audit['sweep_level']
        nearest=round(level/100)*100
        audit.update(round_level=nearest,round_distance=round(abs(level-nearest),6))
        if settings.pa_pattern_version==2 and abs(level-nearest)>ROUND_TOLERANCE:
            # A later order cursor must not erase the morning's virtual reversal.
            track_virtual=True
            pattern_start=max(start,activation)
        if round_entry and abs(level-nearest)<=ROUND_TOLERANCE:
            # The tolerance classifies the opening extreme. The wick must still
            # cross the actual extreme. A red/green sweep can be the reference.
            # A reversal close on the sweep itself is observable at the close.
            # It may break a reference from the opening three minutes.
            earliest=max(start,activation-minute)
            round_start=max(earliest,scan_start or start)
            audit.update(stage='waiting_confirmation',activation_time=activation.isoformat(),
                         pattern_scan_start=round_start.isoformat(),timeframe_minutes=1,
                         round_entry=True,initial_rule='round_opening_reversal',retest_rule='none')
            opposite=None
            cursor=opening
            while True:
                if cursor+minute>end:
                    end=yield None,dict(audit,reason='Waiting for the first one-minute reversal after the round opening level sweep')
                    continue
                bar=required(cursor)
                known=cursor+minute
                forward=bar.close>bar.open if bull else bar.close<bar.open
                if not forward and bar.close!=bar.open:opposite=bar
                if (cursor>=earliest and known<cutoff and forward and opposite is not None
                        and (bar.close>opposite.high if bull else bar.close<opposite.low)):
                    if cursor<round_start:
                        # This first reversal was already processed or rejected.
                        audit.pop('round_entry')
                        break
                    audit.update(stage='confirmed',confirmation_candle=cursor.isoformat(),
                        opposite_candle=opposite.timestamp.isoformat(),confirmation_close=bar.close,
                        confirmation_level=opposite.high if bull else opposite.low,signal_time=known.isoformat(),
                        confirmation_close_known=known.isoformat(),entry_not_before=entry_not_before(known,settings).isoformat(),
                        confirming_bar=bar.model_dump(mode='json'),opposite_bar=opposite.model_dump(mode='json'))
                    return known,audit
                cursor+=minute
            for key in ('initial_rule','retest_rule'):
                audit.pop(key,None)
            audit['timeframe_minutes']=settings.pa_timeframe_minutes
    cursor=opening+math.ceil((pattern_start-opening)/period)*period
    audit.update(stage='waiting_initial_move',activation_time=activation.isoformat(),pattern_scan_start=cursor.isoformat())
    previous_bar=None;opposite=None;anchor=None
    if track_virtual and period==minute and pattern_start==activation:
        sweep=required(activation-minute)
        if (sweep.close<sweep.open if bull else sweep.close>sweep.open):
            opposite=sweep
    running_sweep=settings.pa_pattern_version==2 and not gap
    audit['retest_rule']='updated_day_extreme_sweep' if running_sweep else 'anchor_retest'
    day_low=float('inf');day_high=0
    extreme_time=None
    while cursor+period>end:
        if track_virtual and end>=boundary+minute:
            late_start=max(boundary,start,activation-minute,scan_start or start)
            return (yield from _late_reversal(required,opening,late_start,end,cutoff,bull,audit,settings))
        end=yield _waiting(audit,end,cutoff,bull)
    if running_sweep:
        stamp=opening
        while stamp<cursor:
            candle=required(stamp)
            if (candle.low<=day_low if bull else candle.high>=day_high):extreme_time=stamp
            day_low=min(day_low,candle.low);day_high=max(day_high,candle.high)
            stamp+=minute
    while True:
        if track_virtual and 'virtual_reversal' not in audit and cursor+period>boundary and end>=boundary+minute:
            late_start=max(boundary,start,activation-minute,scan_start or start)
            return (yield from _late_reversal(required,opening,late_start,end,cutoff,bull,audit,settings))
        if cursor+period>end:
            end=yield _waiting(audit,end,cutoff,bull)
            continue
        rows=[];stamp=cursor
        while stamp<cursor+period:
            if stamp not in bars:raise MissingPatternData(f'Missing Nifty minute for price action: {stamp:%Y-%m-%d %H:%M}')
            rows.append(bars[stamp]);stamp+=minute
        bar=Bar(timestamp=cursor,open=rows[0].open,close=rows[-1].close,
            high=max(b.high for b in rows),low=min(b.low for b in rows),volume=sum(b.volume for b in rows))
        known=cursor+period
        prior_extreme=day_low if bull else day_high
        if track_virtual and (bar.low<=day_low if bull else bar.high>=day_high):
            extreme_time=next(b.timestamp for b in reversed(rows)
                              if (b.low==bar.low if bull else b.high==bar.high))
        day_low=min(day_low,bar.low);day_high=max(day_high,bar.high)
        if running_sweep:audit.update(updated_day_low=day_low,updated_day_high=day_high)
        forward=bar.close>bar.open if bull else bar.close<bar.open
        backward=bar.close<bar.open if bull else bar.close>bar.open
        if audit['stage']=='waiting_initial_move':
            if backward:opposite=bar
            two=previous_bar is not None and forward and (previous_bar.close>previous_bar.open if bull else previous_bar.close<previous_bar.open)
            reference=previous if settings.pa_breakout_reference=='previous_day' else opposite if settings.pa_breakout_reference=='opposite_candle' else previous_bar
            breakout=forward and reference is not None and (bar.close>reference.high if bull else bar.close<reference.low)
            if breakout or (two and settings.pa_initial_rule=='two_or_breakout'):
                first=bar if breakout else previous_bar
                anchor=(min(first.low,bar.low) if bull else max(first.high,bar.high)) if settings.pa_anchor=='extreme' else (first.low if bull else first.high)
                audit.update(stage='waiting_retest',anchor=anchor,initial_start=first.timestamp.isoformat(),
                    initial_confirmed_at=known.isoformat(),initial_rule=settings.pa_breakout_reference+'_breakout' if breakout else 'two_consecutive_candles',
                    initial_reference=reference.timestamp.isoformat() if reference is not None else None,
                    anchor_candle=first.model_dump(mode='json'))
                if track_virtual:
                    # This is the first reversal only. The sweep may deepen all
                    # the way through this candle, but never use the entry bar.
                    extreme=day_low if bull else day_high
                    hundred=round(extreme/100)*100
                    distance=round(abs(extreme-hundred),6)
                    if (check_extreme and distance<=ROUND_TOLERANCE and known<cutoff
                            and (not scan_start or cursor>=scan_start)
                            and opposite is not None
                            and (bar.close>opposite.high if bull else bar.close<opposite.low)):
                        audit.update(stage='confirmed',round_entry=True,round_sweep_entry=True,
                            initial_rule='round_sweep_reversal',retest_rule='none',
                            sweep_extreme=extreme,sweep_extreme_time=extreme_time.isoformat(),
                            sweep_round_level=hundred,sweep_round_distance=distance,
                            confirmation_candle=cursor.isoformat(),confirmation_close=bar.close,
                            opposite_candle=opposite.timestamp.isoformat(),
                            confirmation_level=opposite.high if bull else opposite.low,
                            signal_time=known.isoformat(),confirmation_close_known=known.isoformat(),
                            entry_not_before=entry_not_before(known,settings).isoformat(),
                            confirming_bar=bar.model_dump(mode='json'),opposite_bar=opposite.model_dump(mode='json'))
                        return known,audit
                    audit['virtual_reversal']=dict(bias=bias,confirmed_at=known.isoformat(),
                        candle=cursor.isoformat(),close=bar.close,spot_time=extreme_time.isoformat(),
                        spot_level=extreme,rule=audit['initial_rule'])
                opposite=None
        elif audit['stage']=='waiting_retest':
            if backward:opposite=bar
            retested=(bar.low<prior_extreme if bull else bar.high>prior_extreme) if running_sweep else (bar.low<=anchor if bull else bar.high>=anchor)
            if retested:
                audit.update(stage='waiting_confirmation',retest_candle=bar.timestamp.isoformat(),retest_known_at=known.isoformat(),
                    retest_bar=bar.model_dump(mode='json'),retest_level=prior_extreme if running_sweep else anchor)
                if 'virtual_reversal' in audit:
                    audit['virtual_reversal']['second_sweep']=cursor.isoformat()
        else:
            if backward:opposite=bar
            if forward and opposite is not None and (bar.close>opposite.high if bull else bar.close<opposite.low):
                # Retest and confirmation must be separate closed candles.
                if scan_start and cursor<scan_start:
                    # Do not replay a reversal already processed before this scan.
                    audit['stage']='waiting_retest'
                    opposite=None
                elif known<cutoff:
                    audit.update(stage='confirmed',confirmation_candle=bar.timestamp.isoformat(),
                        opposite_candle=opposite.timestamp.isoformat(),confirmation_level=opposite.high if bull else opposite.low,
                        confirmation_close=bar.close,signal_time=known.isoformat(),
                        entry_not_before=entry_not_before(known,settings).isoformat(),
                        confirming_bar=bar.model_dump(mode='json'),opposite_bar=opposite.model_dump(mode='json'))
                    return known,audit
        previous_bar=bar;cursor+=period


def _waiting(audit,end,cutoff,bull):
    audit=dict(audit)
    audit['reason']='No complete price-action confirmation before square-off' if end>=cutoff else 'Waiting for completed price-action candles'
    if 'virtual_reversal' in audit:
        level=audit['virtual_reversal']['spot_level']
        audit['reason']=(f"Virtual first reversal. Waiting for Nifty to break {'below' if bull else 'above'} {level:,.2f}"
                         if audit['stage']=='waiting_retest' else 'Second sweep confirmed. Waiting for a fresh reversal')
    return None,audit
