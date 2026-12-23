"""Expired OPTSTK premiums, joined by actual strike rather than rolling label.

Absolute expiry and historical units are user-verified inputs: the endpoint
does not supply them. This provider is for replay only; IDs are not broker IDs.
"""
import hashlib
import json
import math
from datetime import datetime,timedelta
from .models import Bar,IST,now_ist
from .dhan import unwrap


def parse_series(raw,kind,day):
    raw=unwrap(raw)
    values=raw.get(kind.lower()) if isinstance(raw,dict) else None
    if not isinstance(values,dict):raise ValueError('Expired stock-option response has no '+kind+' series')
    stamps=values.get('timestamp')
    if not isinstance(stamps,list):raise ValueError('Expired stock-option response has no timestamp array')
    fields=('open','high','low','close','strike','volume')
    if any(not isinstance(values.get(k),list) or len(values[k])!=len(stamps) for k in fields):
        raise ValueError('Expired stock-option OHLC/strike/volume arrays disagree')
    result=[];seen=set()
    for i,stamp in enumerate(stamps):
        try:
            at=datetime.fromtimestamp(float(stamp),IST)
            nums={k:float(values[k][i]) for k in fields}
        except (TypeError,ValueError,OverflowError,OSError):
            raise ValueError('Invalid expired stock-option candle') from None
        if at.date()!=day:continue
        if at.second or at.microsecond or at in seen:raise ValueError('Duplicate or non-minute rolling candle')
        seen.add(at)
        if not all(math.isfinite(v) for v in nums.values()):raise ValueError('Non-finite rolling premium/strike')
        # A broker zero placeholder is missing coverage, never a free option.
        if all(nums[k]==0 for k in ('open','high','low','close')):continue
        if any(nums[k]<=0 for k in ('open','high','low','close','strike')) or nums['volume']<0:
            raise ValueError('Invalid expired stock-option price or strike')
        strike=nums.pop('strike')
        bar=Bar(timestamp=at,**nums)
        result.append(dict(strike=strike,bar=bar.model_dump(mode='json')))
    return result


class RollingStockOptionHistory:
    def __init__(self,data,broker,expiry,expiry_code,units,cancel=lambda:False,progress=lambda *a:None,master=None,calendar=None):
        self.data=data;self.broker=broker;self.expiry=str(expiry) if expiry else None;self.expiry_code=expiry_code
        self.master=master
        self.units={r.symbol:r for r in units};self.cancel=cancel;self.progress=progress
        self.used=[];self.memory={}
        self.calendar=calendar
        self.listed={}

    def prepare_day(self,day):
        if self.calendar is not None:
            # Bound memory to a single session. Raw snapshots and lanes remain on disk.
            self.memory.clear()
            self.master.days.clear()
            self.master.prepare(day,self.calendar[day])
        elif self.master:self.master.prepare(day)

    def series(self,selected,day,kind,offset):
        payload=dict(securityId=str(selected['security_id']),exchangeSegment='NSE_FNO',instrument='OPTSTK',
            expiryFlag='MONTH',expiryCode=self.expiry_code,strike='ATM' if offset==0 else f'ATM{offset:+d}',
            drvOptionType='CALL' if kind=='CE' else 'PUT',interval='1',
            requiredData=['open','high','low','close','strike','volume'],
            fromDate=str(day),toDate=str(day+timedelta(days=1)))
        key=hashlib.sha256(('stock-rolling-v1:'+json.dumps(payload,sort_keys=True)).encode()).hexdigest()
        if key not in self.memory:
            if self.cancel():raise ValueError('Stock-option history cancelled')
            saved=self.data.store.get('stock_option_rolling',key)
            if saved is None:
                self.progress(0,7,f"Downloading {selected['symbol']} {kind} {payload['strike']} expired premiums")
                rows=parse_series(self.broker.call('POST','/charts/rollingoption',payload,'history'),kind,day)
                if self.cancel():raise ValueError('Stock-option history cancelled')
                saved=dict(request=payload,rows=rows)
                if rows:self.data.store.put('stock_option_rolling',key,saved)
            self.memory[key]=saved
        return key,self.memory[key]['rows']

    def __call__(self,selected,spot,known,bias):
        day=known.date();symbol=selected['symbol'];kind='CE' if bias=='bullish' else 'PE'
        resolved=None
        if self.master:
            resolved=self.master.resolve(selected,day,spot,kind,self.expiry_code,self.expiry)
            expiry=resolved['expiry'];lot_size=resolved['lot_size'];tick_size=resolved['tick_size']
            if self.calendar is not None and expiry>=str(now_ist().date()):
                from .stock_options import OptionHistory
                if expiry not in self.listed:
                    self.listed[expiry]=OptionHistory(self.data,self.broker,expiry,self.cancel)
                provider=self.listed[expiry]
                contract,rows=provider(selected,spot,known,bias)
                if (any(contract[k]!=resolved[k] for k in ('symbol','strike','expiry','option_type','tick_size','lot_size'))
                        or str(contract['security_id'])!=resolved['exchange_contract_id']):
                    raise ValueError(f'Listed {symbol} option disagrees with the historical NSE contract')
                contract.update(resolved,history_source='dhan_fixed_contracts')
                self.used.append(dict(provider.used[-1],contract=contract))
                return contract,rows
            if expiry>=str(now_ist().date()):raise ValueError(f'{symbol} historical series resolves unexpired {expiry}; use listed fixed-contract history')
        else:
            expiry=self.expiry
            if symbol not in self.units:raise ValueError(f'Missing verified historical lot/tick size for {symbol}; add it to rolling history settings')
            unit=self.units[symbol];lot_size=unit.lot_size;tick_size=unit.tick_size
        if str(day)>expiry:raise ValueError('Historical option expiry precedes the selected stock session')
        pre=known-timedelta(minutes=1);merged={};pre_strikes={};sources=[]
        for offset in range(-3,4):
            key,rows=self.series(selected,day,kind,offset);sources.append(key)
            for row in rows:
                b=Bar.model_validate(row['bar']);strike=row['strike'];identity=(b.timestamp,strike)
                if identity in merged and merged[identity]!=b:
                    raise ValueError(f'Rolling series disagree for {symbol} {strike:g}{kind} at {b.timestamp:%H:%M}')
                merged[identity]=b
                if b.timestamp==pre:pre_strikes[offset]=strike
        if not resolved and not all(i in pre_strikes for i in (-1,0,1)):
            raise ValueError(f'Missing pre-entry ATM/adjacent strikes for {symbol} at {pre:%H:%M}; cannot select ATM without future data')
        if not resolved and not pre_strikes[-1]<pre_strikes[0]<pre_strikes[1]:
            raise ValueError('Expired ATM neighbour strikes are inconsistent')
        available=sorted(set(pre_strikes.values()))
        if resolved:
            strike=resolved['strike']
            if (pre,strike) not in merged:raise ValueError(f'Missing pre-entry rolling coverage for exact historical contract {symbol} {expiry} {strike:g}{kind} at {pre:%H:%M}')
        else:
            if not available[0]<=spot<=available[-1]:raise ValueError('Pre-entry stock price lies outside rolling strike coverage')
            strike=min(available,key=lambda k:(abs(k-spot),k))
        contract=dict(symbol=symbol,underlying_security_id=str(selected['security_id']),
            security_id=f'rolling:{selected["security_id"]}:{expiry}:{kind}:{strike:g}',
            expiry=expiry,strike=strike,option_type=kind,lot_size=lot_size,tick_size=tick_size,
            instrument='OPTSTK',exchange_segment='NSE_FNO',atm_reference=spot,atm_tie_rule='lower_strike',
            history_source='dhan_expired_rolling',expiry_code=self.expiry_code,
            metadata_basis='USER_VERIFIED expiry/series and historical lot/tick sizes',
            selection_reference_time=pre.isoformat(),selection_known_at=known.isoformat())
        if resolved:contract.update(resolved)
        self.used.append(dict(contract=contract,date=str(day),rolling_cache_keys=sources,coverage='ATM +/-3; selected actual strike stays fixed'))
        # Later ATM moves only change which lane supplies the same strike.
        # No backfill, interpolation or substitute contract is allowed.
        return contract,[bar for (stamp,k),bar in sorted(merged.items()) if k==strike]
