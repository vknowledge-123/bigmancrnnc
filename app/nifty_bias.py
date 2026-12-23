"""Shared Nifty daily bias, based exclusively on completed trading sessions."""
from .strategy import previous_candles,bias_from
from .dhan import BrokerError
from datetime import datetime,time,timedelta
from .models import IST
from copy import deepcopy
from .price_action import PatternBars,entry_signal,MissingPatternData,shortcut_rejection


def level_breaks(rows,source,*,other=None,rejected=None):
    """Find the nearest break per side, checking the same dates in the paired series."""
    if len(rows)<4:return []
    last=rows[-1]
    events=[]
    for side in ('resistance','support'):
        high=side=='resistance'
        extreme=last.high if high else last.low
        for i in range(len(rows)-4,-1,-1):
            anchor=rows[i]
            level=anchor.high if high else anchor.low
            between=rows[i+1:-1]
            # Even an equal high or low invalidates that side of the anchor.
            limit=max(b.high for b in between) if high else min(b.low for b in between)
            if not (limit<level<extreme if high else limit>level>extreme):
                continue
            event=dict(source=source,side=side,level=level,extreme=extreme,
                between=len(between),intervening_extreme=limit,
                anchor=str(anchor.timestamp.date()),broken=str(last.timestamp.date()))
            if other is not None:
                # Futures may trade at a premium or discount. Compare each
                # market with its own high/low on the same reference date.
                other_level=other[i].high if high else other[i].low
                middle=other[i+1:-1]
                peak=max(middle,key=lambda b:b.high) if high else min(middle,key=lambda b:b.low)
                other_limit=peak.high if high else peak.low
                event.update(other_source='Nifty futures' if source=='Nifty spot' else 'Nifty spot',
                             other_level=other_level,other_intervening_extreme=other_limit,
                             other_extreme_date=str(peak.timestamp.date()))
                if (other_limit>=other_level if high else other_limit<=other_level):
                    if rejected is not None:rejected.append(event)
                    # An older reference can still qualify in both markets.
                    continue
            events.append(event)
            break
    return events


def index_bias(daily,session,s,futures=None):
    """Extend cash-family signals without changing the option-selling engine."""
    info=daily_bias(daily,session,s.nifty.bias_rule_version)
    if not s.use_index_rules():return info
    # A daily level break can independently make either colour sequence mixed.
    # Align with the 15 calendar days already downloaded for Nifty option
    # history. A longer merged dataset must not change the earlier signals.
    count=sum(session-timedelta(days=15)<=b.timestamp.date()<session for b in daily)
    if count<4:
        info['levels_status']='Fewer than four completed daily candles'
        return info
    refs=previous_candles(daily,session,count)
    dates=[b.timestamp.date() for b in refs]
    try:
        rows=futures(dates) if callable(futures) else futures
    except BrokerError:
        # Only an independently mixed two-candle bias can survive missing futures.
        if info['bias']!='mixed':raise
        rows=[]
    aligned={}
    for bar in rows or []:
        day=bar.timestamp.date()
        if day not in dates:continue
        if day in aligned:raise ValueError(f'Duplicate Nifty futures session {day}')
        aligned[day]=bar
    missing=[str(day) for day in dates if day not in aligned]
    if missing:
        info['levels_status']='Missing Nifty futures sessions '+', '.join(missing)
        if info['bias']!='mixed':raise ValueError(info['levels_status'])
        info.update(level_breaks=[],level_dates=list(map(str,dates)))
        return info
    future_refs=[aligned[d] for d in dates]
    rejected=[]
    events=level_breaks(refs,'Nifty spot',other=future_refs,rejected=rejected)
    events.extend(level_breaks(future_refs,'Nifty futures',other=refs,rejected=rejected))
    info['levels_status']='Checked the same intervening sessions in Nifty spot and near-month futures'
    if rejected:info['level_rejections']=rejected
    if not events:
        info['levels_status']+='. No break qualified with at least two intervening sessions clear in both markets.'
    info.update(level_breaks=events,level_dates=list(map(str,dates)))
    if events:
        info.update(base_reason=info['reason'],bias='mixed',reason='daily_'+events[0]['side']+'_break',
                    allowed_directions=['bullish','bearish'])
    return info


def daily_bias(daily,session,version=2):
    if version not in (1,2):raise ValueError('Unsupported Nifty bias rule version')
    refs=previous_candles(daily,session,2 if version==2 else 1)
    latest=refs[-1];direction=bias_from(latest)
    result=dict(version=version,bias=direction,reason='previous_daily_'+direction,allowed_directions=[] if direction=='skip' else [direction],
                references=[bar.model_dump(mode='json') for bar in refs])
    if version!=2 or direction=='skip':return result
    earlier=refs[-2];earlier_direction=bias_from(earlier)
    if earlier_direction==direction=='bearish':
        mixed=latest.high>earlier.high
        reason='two_red_higher_high'
    else:
        mixed=latest.low<earlier.low
        if earlier_direction=='bullish' and direction=='bearish':
            reason='red_breaks_previous_green_low'
            result['green_to_red']=dict(green_low=earlier.low,red_low=latest.low,broken=mixed)
        elif earlier_direction=='bearish' and direction=='bullish':
            reason='green_lower_low'
            result['red_to_green']=dict(red_low=earlier.low,green_low=latest.low,broken=mixed)
        elif earlier_direction=='bullish':
            reason='two_green_lower_low'
        else:
            reason='breaks_previous_doji_low'
    if mixed:result.update(bias='mixed',reason=reason)
    result['allowed_directions']=['bullish','bearish'] if mixed else [direction]
    return result


def breakouts(spot,day,asof,start='10:15'):
    """Compare each closed minute with extremes known BEFORE that minute."""
    minute=timedelta(minutes=1);stamp=datetime.combine(day,time(9,15),IST)
    boundary=datetime.combine(day,time.fromisoformat(start),IST)
    index={b.timestamp:b for b in spot if b.timestamp.date()==day}
    high=None;low=None;events=[]
    while stamp+minute<=asof:
        bar=index.get(stamp)
        if bar is None:raise MissingPatternData(f'Missing Nifty minute for direction: {stamp:%Y-%m-%d %H:%M}')
        if stamp>=boundary and high is not None:
            direction='bullish' if bar.close>high else 'bearish' if bar.close<low else None
            if direction:events.append(dict(bias=direction,time=(stamp+minute).isoformat(),candle=stamp.isoformat(),day_high=high,day_low=low,close=bar.close))
        high=max(high or bar.high,bar.high);low=min(low or bar.low,bar.low);stamp+=minute
    return events


def direction_at(events,known,fallback):
    return next((e['bias'] for e in reversed(events) if datetime.fromisoformat(e['time'])<=known),fallback)


def adjustment_candidate(spot,day,entry,bias,settings,daily=None):
    adaptive=settings.management_mode=='adaptive_v1'
    if not settings.directional_adjustment and not adaptive:return None
    cutoff=datetime.combine(day,time.fromisoformat(settings.exit_time),IST)
    if adaptive:
        from .market_context import adaptive_events
        events=adaptive_events(spot,daily or [],day,cutoff,settings.adjustment_time)
    else:events=breakouts(spot,day,cutoff,settings.adjustment_time)
    return next((e for e in events
                 if entry<datetime.fromisoformat(e['time'])<cutoff and e['bias']!=bias),None)


def replay_entry(spot,daily,day,settings):
    """Use the same first eligible entry for index spreads and their history downloads."""
    cursor=None
    while True:
        known,audit=first_entry(spot,daily,day,settings,scan_start=cursor)
        if not known or not audit.get('single_sweep_entry'):return known,audit
        price=next((b.open for b in spot if b.timestamp==known),None)
        if not shortcut_rejection(audit,price):return known,audit
        cursor=known+timedelta(minutes=1)


def first_entry(spot,daily,day,settings,asof=None,scan_start=None,opening_setups=False,allowed_setups=None,early_low_version=1,previous_minutes=None,early_low_trend_rule='structure',bias_info=None,round_entry=False,resume_after=None,gap_range=None,scan_cache=None):
    info=bias_info or daily_bias(daily,day,settings.bias_rule_version)
    previous=previous_candles(daily,day,1)[-1]
    cutoff=datetime.combine(day,time.fromisoformat(settings.exit_time),IST)
    end=min(asof or cutoff,cutoff)
    if allowed_setups is not None:
        from .stock_models import SPECIAL_ENTRY_SETUPS
        allowed_setups=set(allowed_setups)
        opening_setups=bool(allowed_setups & SPECIAL_ENTRY_SETUPS)
        if not allowed_setups:return None,dict(stage='setups_disabled',bias=info['bias'],daily_bias=info,reason='All Nifty entry setups are disabled',enabled_entry_setups=[])
    if settings.bias_rule_version==1 and not opening_setups and allowed_setups is None:
        known,audit=entry_signal(spot,previous,day,settings,asof,scan_start)
        return known,dict(audit,bias=info['bias'],daily_bias=info)
    if info['bias']=='skip':return None,dict(stage='doji',bias='skip',daily_bias=info,reason='Previous Nifty candle is a doji')
    # Walk known minutes in order, returning immediately on the first signal.
    # Later missing bars and later breakouts cannot alter an earlier entry.
    effective=settings.model_copy(update={'entry_confirmation':'price_action'}) if info['bias']=='mixed' else settings
    minute=timedelta(minutes=1)
    opening=datetime.combine(day,time(9,15),IST)
    boundary=datetime.combine(day,time.fromisoformat(settings.adjustment_time),IST)
    start=datetime.combine(day,time.fromisoformat(settings.entry_time),IST)
    if resume_after is not None:scan_start=None
    # Commit state only on a successful scan. A corrected closed bar, changed
    # settings or fresh post-rejection cursor forces a replay from the open.
    cache=scan_cache if scan_cache is not None else {}
    saved=cache.pop('snapshot',None)
    if scan_cache is not None:
        key=(day,settings.model_dump_json(),info,scan_start,resume_after,opening_setups,
             allowed_setups,early_low_version,early_low_trend_rule,round_entry,gap_range,
             previous.model_dump(),[(b.timestamp,b.open,b.high,b.low,b.close) for b in previous_minutes or []])
        prefix=tuple((b.timestamp,b.open,b.high,b.low,b.close,b.volume) for b in spot
                     if b.timestamp.date()==day and b.timestamp+minute<=end)
    if (saved and key==saved[0] and end>=saved[2] and prefix[:len(saved[1])]==saved[1]):
        if saved[3] is None or prefix==saved[1] and end.replace(second=0,microsecond=0)==saved[2].replace(second=0,microsecond=0):
            cache['snapshot']=saved
            return deepcopy(saved[4])
        stamp,special,spent_opening,cursors,audits,events,high,low,session_bars=saved[3]
        index=session_bars.index
        # Discard any unfinished future bars from the previous input view.
        for t in tuple(index):
            if t>=stamp:del index[t]
        index.update((b.timestamp,b) for b in spot if stamp<=b.timestamp and b.timestamp.date()==day)
        if scan_start is not None:start=max(start,scan_start)
    else:
        stamp=opening
        index={b.timestamp:b for b in spot if b.timestamp.date()==day}
        session_bars=PatternBars(index)
        spent_opening=set()
        from .opening_stock_signals import OpeningStockSignals
        special=OpeningStockSignals(previous,allowed_setups,early_low_version,previous_minutes,early_low_trend_rule,gap_range) if opening_setups and (scan_start is None or scan_start<=start) else None
        if scan_start is not None:start=max(start,scan_start)
        cursors={d:scan_start for d in ('bullish','bearish')};audits={};events=[];high=None;low=None
    def finish(result,waiting=False):
        if scan_cache is None:return result
        state=(stamp,special,spent_opening,cursors,audits,events,high,low,session_bars) if waiting else None
        cache['snapshot']=(deepcopy(key) if not saved or saved[0]!=key else saved[0],prefix,end,state,result)
        return deepcopy(result)
    def virtual_reversals():
        return [a['virtual_reversal'] for direction,a in audits.items()
                if 'virtual_reversal' in a and info['bias'] in ('mixed',direction)]
    while stamp+minute<=end:
        bar=index.get(stamp)
        if bar is None:raise MissingPatternData(f'Missing Nifty minute for direction: {stamp:%Y-%m-%d %H:%M}')
        known=stamp+minute
        # Only the legacy spread profile uses timed breakout direction overrides.
        if allowed_setups is None and not opening_setups and settings.bias_rule_version==2 and stamp>=boundary and high is not None:
            direction='bullish' if bar.close>high else 'bearish' if bar.close<low else None
            if direction:events.append(dict(bias=direction,time=known.isoformat(),candle=stamp.isoformat(),day_high=high,day_low=low,close=bar.close))
        high=max(high or bar.high,bar.high);low=min(low or bar.low,bar.low)
        special_audit=special.update(bar,known) if special else None
        if special_audit and resume_after is not None:
            key=special_audit['entry_setup']
            if known<=resume_after:spent_opening.add(key)
            if key in spent_opening:special_audit=None
        if known>=start:
            allowed=direction_at(events,known,info['bias'])
            if effective.entry_confirmation=='none':
                if known==start:
                    return known,dict(mode='scheduled',stage='confirmed',signal_time=known.isoformat(),bias=allowed,daily_bias=info,direction_event=events[-1] if events else None)
                break
            candidates=[]
            if special_audit and known<cutoff and allowed in ('mixed',special_audit['bias']):
                candidates.append((known,special_audit['bias'],special_audit))
            for direction in ('bullish','bearish'):
                first=index[datetime.combine(day,time(9,15),IST)]
                gap=first.open>previous.high if direction=='bullish' else first.open<previous.low
                setup_key=('gap_anchor_' if gap else 'sweep_')+direction
                if allowed_setups is not None and setup_key not in allowed_setups:
                    audits[direction]=dict(stage='setup_disabled',entry_setup=setup_key,reason='This Nifty entry setup is disabled')
                    continue
                signal,audit=entry_signal(session_bars,previous,day,effective,known,cursors[direction],bias_override=direction,round_entry=round_entry)
                audit['entry_setup']=setup_key
                audits[direction]=audit
                if signal is None:continue
                if resume_after is not None and signal<=resume_after:
                    cursors[direction]=resume_after
                    continue
                if allowed in ('mixed',direction):candidates.append((signal,direction,audit))
                else:cursors[direction]=signal+minute
            if candidates:
                candidates.sort(key=lambda item:item[0]);signal,direction,audit=candidates[0]
                if any(c[0]==signal and c[1]!=direction for c in candidates[1:]):
                    return None,dict(stage='ambiguous_confirmation',bias='mixed',daily_bias=info,reason='Both directions confirmed simultaneously; no first signal')
                return finish((signal,dict(audit,bias=direction,daily_bias=info,direction_event=events[-1] if events else None,
                    gap_invalidation=special.gap_invalidation if special else None,
                    virtual_reversals=virtual_reversals(),
                    early_low_context=special.prior_context if special else None,
                    early_low_status=('Confirmed' if audit.get('entry_setup')=='early_low_rejection' else special.early_low_status()) if special else None,
                    enabled_entry_setups=sorted(allowed_setups) if allowed_setups is not None else None)))
        stamp+=minute
    invalid=special.gap_invalidation if special else None
    return finish((None,dict(stage='waiting_directional_confirmation',bias=direction_at(events,end,info['bias']),daily_bias=info,
        gap_invalidation=invalid,
        virtual_reversals=virtual_reversals(),
        directions=audits,direction_events=events,early_low_context=special.prior_context if special else None,
        early_low_trigger=special.long_trigger if special else None,early_low_status=special.early_low_status() if special else None,enabled_entry_setups=sorted(allowed_setups) if allowed_setups is not None else None,
        reason=invalid['reason'] if invalid else 'Waiting for an enabled Nifty setup in an allowed direction' if allowed_setups is not None else 'Waiting for price action in an allowed Nifty direction')),waiting=True)
