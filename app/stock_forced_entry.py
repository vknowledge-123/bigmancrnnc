"""Explicit first-entry overrides; ranking and execution safeguards still apply."""
from datetime import timedelta


def bias_info(direction):
    return dict(bias=direction,reason='explicit_direction_override',allowed_directions=[direction],references=[])


def signal(known,direction,source):
    return known,dict(mode='forced_direction',stage='confirmed',bias=direction,
        entry_setup='forced_'+direction,source=source,signal_time=known.isoformat(),
        entry_not_before=(known+timedelta(seconds=1)).isoformat(),
        ranking_candle=(known-timedelta(minutes=1)).isoformat(),
        reason='Explicit direction override; Nifty pattern, daily bias and stock confirmation bypassed')
