"""Pure stock ranking, confirmation and risk functions shared by every mode."""
from datetime import datetime,time,timedelta
from decimal import Decimal,ROUND_FLOOR,ROUND_CEILING
import math
from .models import IST
from .price_action import MissingPatternData
from .stock_sectors import sectors_for
from .sector_sync import candle_matches,completed,select_sector


def rounded(price,tick,up=False):
    t=Decimal(str(tick));p=Decimal(str(price))
    return float((p/t).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)*t)


def ranking(context,known,bias,settings=None):
    selected,rows,_=ranking_with_sync(context,known,bias,settings)
    return selected,rows


def ranking_with_sync(context,known,bias,settings):
    stamp=known-timedelta(minutes=1);rows=[]
    synchronized=settings is not None and settings.sector_sync_enabled
    prioritize=settings is not None and settings.max_stock_match_enabled
    sync_audit=select_sector(context,known,bias,settings) if synchronized else None
    gap_filter=settings is not None and settings.opening_gap_filter_version==1
    opening=datetime.combine(known.date(),time(9,15),IST)
    try:
        nifty=completed(context.get('nifty',[]),known,'NIFTY 50')
    except MissingPatternData as exc:
        if prioritize:raise
        nifty=[]
        nifty_issue=str(exc)
    else:
        nifty_issue=None if nifty else 'No completed Nifty minutes'
    for member in context['members']:
        symbol=member['symbol'];index={b.timestamp:b for b in context['stocks'][symbol]}
        bar=index.get(stamp);previous=context['previous'][symbol]
        if bar is None:raise MissingPatternData(f'Missing ranking candle: {symbol} {stamp:%H:%M}')
        if previous.timestamp.date()>=known.date():raise ValueError('Ranking reference must precede the trading session')
        gap=None;opened=None;gap_allowed=True
        if gap_filter:
            first=index.get(opening)
            if first is None:raise MissingPatternData(f'Missing opening candle for gap filter: {symbol} {opening:%Y-%m-%d %H:%M}')
            if known<opening+timedelta(minutes=1):raise MissingPatternData('Opening candle is not completed for ranking')
            opened=first.open
            gap=(Decimal(str(opened))-Decimal(str(previous.close)))/Decimal(str(previous.close))*100
            gap_allowed=abs(gap)<=Decimal('2')
        # Large discontinuities require a verified corporate-action reference,
        # not an invented adjustment to yesterday's close.
        change=(bar.close/previous.close-1)*100
        if abs(change)>35 and gap_allowed:raise ValueError(f'{symbol}: price discontinuity; verify corporate-action reference prices')
        matches=pct=None
        issue=nifty_issue
        if nifty:
            try:
                aligned=completed(context['stocks'][symbol],known,symbol,kind='stock')
                matches,pct=candle_matches(nifty,aligned)
            except MissingPatternData as exc:
                issue=str(exc)
        rows.append(dict(symbol=symbol,security_id=member['security_id'],tick_size=member['tick_size'],
            stock_matched_candles=matches,stock_match_total=len(nifty),stock_match_pct=pct,
            stock_match_issue=issue,max_stock_match_enabled=prioritize,
            previous_close=previous.close,price=bar.close,change_pct=change,bar_time=stamp.isoformat(),
            session_open=opened,opening_gap_pct=float(gap) if gap is not None else None,
            opening_gap_allowed=gap_allowed,opening_gap_filter_version=1 if gap_filter else 0))
    # All complete rows have the same denominator. Compare exact counts before
    # percentage change so rounding in the display cannot create a tie.
    def rank_key(row):
        matches=row['stock_matched_candles']
        priority=-(matches if matches is not None else -1) if prioritize else 0
        return priority,(-row['change_pct'] if bias=='bullish' else row['change_pct']),row['symbol']
    rows.sort(key=rank_key)
    filtered=settings is not None and settings.sector_filter_version==1
    version=settings.sector_membership_version if settings else 2
    for row in rows:
        row['sectors']=sectors_for(row['symbol'],version)
        sector=next(iter(row['sectors']),None)
        sector_allowed=not filtered or sector is not None
        directional=row['change_pct']>0 if bias=='bullish' else row['change_pct']<0
        row.update(sector=sector,sector_allowed=sector_allowed,
                   eligible=sector_allowed and directional and row['opening_gap_allowed'])
    if sync_audit:
        _choose_sector(sync_audit,rows)
    first=None
    for rank,row in enumerate(rows,1):
        sector=row['sector'];sector_allowed=row['sector_allowed']
        sync_allowed=not synchronized or sync_audit['selected_sector'] in row['sectors']
        if synchronized and sync_allowed:
            # A shared stock belongs to the preferred qualifying index for this signal.
            sector=row['sector']=sync_audit['selected_sector']
        eligible=row['eligible'] and sync_allowed
        if prioritize and eligible and row['stock_match_issue']:
            raise MissingPatternData(row['stock_match_issue'])
        exclusions=[]
        if not sector_allowed:exclusions.append('Outside supplied sector membership')
        if not row['opening_gap_allowed']:exclusions.append(f"Opening gap {row['opening_gap_pct']:+.4f}% exceeds 2% absolute limit")
        if not sync_allowed:exclusions.append('Outside selected synchronized sector' if sync_audit['selected_sector'] else sync_audit['reason'])
        if exclusions:reason='; '.join(exclusions)
        elif not eligible:reason='No positive gain' if bias=='bullish' else 'No negative loss'
        elif first is None:reason='Selected'
        elif prioritize and row['stock_matched_candles']==first['stock_matched_candles']:
            reason='Same match percentage, lower tie-break rank'
        else:reason='Lower-ranked eligible stock'
        row.update(rank=rank,eligible=eligible,
                   selection_reason=reason,sector_filter_version=1 if filtered else 0)
        if synchronized:
            sector_row=next((x for x in sync_audit['sectors'] if x['sector']==sector),{})
            row.update(sector_sync_allowed=sync_allowed,sector_sync_selected=sync_audit['selected_sector'],
                sector_sync_return_pct=sector_row.get('return_pct'),sector_sync_correlation=sector_row.get('correlation'),sector_sync_match_pct=sector_row.get('match_pct'))
        if eligible and first is None:first=row
    return first,rows,sync_audit


def _choose_sector(audit,base):
    audit['selected_sector']=None
    for row in audit['sectors']:
        row['eligible_stock_count']=sum(r['eligible'] and row['sector'] in r['sectors'] for r in base)
    sectors=sorted((r for r in audit['sectors'] if r['synchronized']),key=lambda r:r['priority'])
    for row in sectors:
        row['selected']=False
        if row['eligible_stock_count'] and audit['selected_sector'] is None:
            audit['selected_sector']=row['sector'];row['selected']=True;row['reason']='Selected sector'
        else:row['reason']='No eligible stocks; try next synchronized sector' if not row['eligible_stock_count'] else 'Synchronized; lower sector preference'
    if sectors:
        audit['status']='selected' if audit['selected_sector'] else 'no_eligible_stock'
        audit['reason']='Selected first preferred synchronized sector with eligible stocks' if audit['selected_sector'] else 'No synchronized sector has a stock passing direction, sector and opening-gap filters'


def stock_confirmation(bars,day,bias,after,deadline,asof=None):
    end=min(deadline,asof or deadline);index={b.timestamp:b for b in bars if b.timestamp.date()==day}
    stamp=datetime.combine(day,time(9,15),IST);opposite=None;bull=bias=='bullish'
    while stamp+timedelta(minutes=1)<=end:
        bar=index.get(stamp)
        if bar is None:raise MissingPatternData(f'Missing selected-stock candle: {stamp:%Y-%m-%d %H:%M}')
        known=stamp+timedelta(minutes=1)
        forward=bar.close>bar.open if bull else bar.close<bar.open
        backward=bar.close<bar.open if bull else bar.close>bar.open
        if known>=after and forward and opposite is not None and (bar.close>opposite.high if bull else bar.close<opposite.low):
            return known,dict(candle=bar.model_dump(mode='json'),opposite=opposite.model_dump(mode='json'),
                level=opposite.high if bull else opposite.low,known_at=known.isoformat(),entry_not_before=(known+timedelta(seconds=1)).isoformat())
        if backward:opposite=bar
        stamp+=timedelta(minutes=1)
    return None,None


def entry_confirmation(bars,day,bias,signal,deadline,s,asof=None,nifty_audit=None):
    """Direct Nifty entry and optional stock confirmation share causal inputs."""
    first_green=bool(nifty_audit and nifty_audit.get('entry_setup')=='early_low_rejection' and nifty_audit.get('early_low_rule_version',1)>=3)
    forced=bool(nifty_audit and nifty_audit.get('mode')=='forced_direction')
    direct_round=bool(nifty_audit and nifty_audit.get('round_entry'))
    if s.entry_trigger=='stock_confirmation' and not first_green and not forced and not direct_round:
        return stock_confirmation(bars,day,bias,signal,deadline,asof)
    if asof is not None and asof<signal:return None,None
    stamp=signal-timedelta(minutes=1)
    bar=next((b for b in bars if b.timestamp==stamp),None)
    if bar is None:raise MissingPatternData(f'Missing entry reference candle: {stamp:%H:%M}')
    return signal,dict(rule='round_sweep_reversal' if direct_round and nifty_audit.get('round_sweep_entry') else 'round_opening_reversal' if direct_round else 'forced_direction' if forced else 'nifty_first_green' if first_green else 'nifty_signal',known_at=signal.isoformat(),
        entry_not_before=(signal+timedelta(seconds=1)).isoformat(),
        candle=bar.model_dump(mode='json'),level=None,
        note='Explicit direction override: stock candle used only for risk reference; no stock breakout required.' if forced else 'Early-long first-green setup overrides the general stock-confirmation setting; this stock candle is only the risk reference.' if first_green else 'Entry follows Nifty confirmation; this stock candle is a risk reference, not an additional confirmation.')


def cost(price,quantity,s,order=True):
    return (s.fee_per_order if order else 0)+price*quantity*s.turnover_cost_bps/10000


def fill(price,side,s):return price*(1+side*s.slippage_bps/10000)


def protection_levels(entry,side,candle,tick,s):
    price=Decimal(str(entry))
    if s.risk_mode=='percentage':
        stop=rounded(price*(1-side*Decimal(str(s.stop_loss_pct))/100),tick,side==1)
    else:
        stop=rounded(candle.low-tick,tick) if side==1 else rounded(candle.high+tick,tick,True)
    risk=side*(price-Decimal(str(stop)));distance=float(risk)
    if stop<=0 or distance<=0:raise ValueError('Entry is beyond the confirmation-candle stop')
    target=rounded(price+side*(price*Decimal(str(s.target_pct))/100 if s.risk_mode=='percentage' else Decimal(str(s.reward_multiple))*risk),tick,side==1)
    if target<=0:raise ValueError('Invalid target price')
    return dict(stop=stop,initial_stop=stop,target=target,initial_risk_per_share=distance,
        cost_sl_trigger=rounded(price+side*Decimal(str(s.cost_sl_trigger_r))*risk,tick,side==1),
        cost_sl_stop=rounded(entry,tick,side==1),cost_sl_active=False)


def risk_plan(entry,side,candle,tick,s):
    levels=protection_levels(entry,side,candle,tick,s);stop=levels['stop'];distance=levels['initial_risk_per_share']
    per_share=distance+(entry+stop)*s.turnover_cost_bps/10000+stop*s.slippage_bps/10000
    qty=min(math.floor(s.position_value_cap/entry),math.floor((s.risk_per_trade-2*s.fee_per_order)/per_share))
    if qty<1:raise ValueError('Risk or position budget cannot fund one share')
    return dict(quantity=qty,entry=entry,**levels,
        planned_risk=round(per_share*qty+2*s.fee_per_order,2),position_value=round(qty*entry,2))


def next_full_candle(stamp,minutes=1):
    opening=stamp.replace(hour=9,minute=15,second=0,microsecond=0)
    period=timedelta(minutes=minutes)
    return opening+(math.floor((stamp-opening)/period)+1)*period


def holding_deadline(entry,s):
    return entry+timedelta(minutes=s.max_holding_minutes) if s.max_holding_minutes is not None else None
