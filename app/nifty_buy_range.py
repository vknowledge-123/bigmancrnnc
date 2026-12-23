"""Session-by-session Nifty replay against dated NSE contracts and Dhan prices."""
from datetime import timedelta
from types import SimpleNamespace

from .dhan import BrokerError
from .nifty_buy import virtual_premium
from .nifty_buy_risk import needs_premium_swing
from .historical_stock_contracts import NiftyContractMaster
from .models import Bar, Dataset, OptionBar, now_ist
from .nifty_buy_backtest import run, summarize
from .nifty_futures import daily_series
from .nifty_buy_gaps import MissingPremium, parse_supplement
from .stock_option_rolling import parse_series
from .strategy import previous_candle


class SessionOptions:
    """Fetch only the contracts/minutes requested by the normal trade simulator."""

    def __init__(self,data,broker,day,prior,spot,cancel):
        self.data,self.broker,self.day,self.cancel=data,broker,day,cancel
        master=NiftyContractMaster(data.store,['NIFTY'],cancel)
        self.expiry,self.contracts=master.nearest(day,prior)
        self.lot_size=next(iter(self.contracts.values()))['lot_size']
        self.master=master.summaries[-1]
        self.spot={b.timestamp:b for b in spot}
        self.listed=self.expiry>=now_ist().date()
        self.sources={}
        self.bars={}
        self.loaded=set()
        self.offsets={}
        self.ids={}
        self.supplement={}
        self.used={}
        self.missing={}
        self.cached_lanes=set()
        self.retried=set()
        self.retry_error=None

    def set_supplement(self,rows):
        for key,(token,bar) in rows.items():
            contract=self.contract(bar.strike,bar.option_type)
            if (bar.expiry!=self.expiry or bar.lot_size!=self.lot_size or
                    token!=contract['exchange_contract_id'] or bar.timestamp.date()!=self.day):
                raise ValueError(f'Supplement does not match the historical NSE contract for {self.day}')
            self.supplement[key]=bar

    @property
    def source(self):
        if self.sources:
            names=set(self.sources.values())
            if self.used:names.add('user CSV')
            return ' / '.join(sorted(names))
        return 'dhan_fixed_contract' if self.listed else 'dhan_rolling_WEEK_1'

    def contract(self,strike,kind):
        row=self.contracts.get((strike,kind))
        if not row:raise ValueError(f'NSE master lacks exact {self.expiry} {strike} {kind}')
        return row

    def provenance(self,strike,kind):
        contract=self.contract(strike,kind)
        source=self.sources[strike,kind]
        if any(k[1:]==(strike,kind) for k in self.used):source+=' + user CSV'
        return dict(master_date=self.master['master_date'],master_sha256=self.master['sha256'],
                    exchange_contract_id=contract['exchange_contract_id'],history_source=source,
                    security_id=self.ids.get((strike,kind)))

    def fixed(self,strike,kind,contract):
        key=(strike,kind)
        if key in self.sources:return self.sources[key]=='dhan_fixed_contract'
        cache=f'v1:OPTIDX:minute:{self.expiry}:{strike}:{kind}:{self.day}'
        # A previously verified exact contract remains usable after it delists.
        # Bind the price chunk to the same pre-open file and exchange token.
        proof=f"{cache}:{self.master['sha256']}:{contract['exchange_contract_id']}"
        chunk=self.data.store.get('nifty_verified_fixed',proof)
        bars=self.data.read(chunk,self.day) if chunk else []
        if not bars:
            if not self.listed:
                self.sources[key]='dhan_rolling_WEEK_1'
                return False
            client=self.broker()
            resolved=client.resolve([dict(strike=strike,option_type=kind)],self.expiry)[0]
            if (any(resolved.get(k)!=contract[k] for k in ('expiry','option_type','lot_size','tick_size','strike'))
                    or str(resolved.get('security_id'))!=contract['exchange_contract_id']):
                raise ValueError('Listed Nifty contract disagrees with the historical NSE master')
            chunk=self.data.chunk(cache,lambda:client.option_history(self.day,resolved,include_open=True),self.cancel)
            bars=self.data.read(chunk,self.day)
            if not bars:raise ValueError(f'No fixed contract candles for {self.day} {strike} {kind}')
            self.data.store.put('nifty_verified_fixed',proof,chunk)
        self.ids[key]=contract['exchange_contract_id']
        self.sources[key]='dhan_fixed_contract'
        # A prior rolling lane for another strike can contain this strike too.
        for identity in [k for k in self.bars if k[1:]==key]:del self.bars[identity]
        for bar in bars:self.bars[bar.timestamp,strike,kind]=bar
        return True

    def lane(self,kind,offset,refresh=False):
        if self.cancel():raise ValueError('Backtest cancelled')
        key=f'v1:OPTIDX:WEEK:1:{self.day}:{kind}:{offset}'
        rows=self.data.store.get('nifty_rolling_lane',key)
        fresh=[]
        if rows is None or refresh:
            req=SimpleNamespace(session_date=self.day,expiry_flag='WEEK',expiry_code=1)
            fresh=parse_series(self.broker().rolling(req,offset,kind),kind,self.day)
            # Keep old observations when a retry only returns part of the day.
            merged={r['bar']['timestamp']:r for r in rows or []}
            for row in fresh:
                ts=row['bar']['timestamp']
                if ts in merged and merged[ts]!=row:
                    raise ValueError(f'Conflicting Dhan rolling history at {ts}')
                merged[ts]=row
            rows=[merged[t] for t in sorted(merged)]
        else:self.cached_lanes.add((kind,offset))
        for row in rows:
            bar=Bar.model_validate(row['bar'])
            strike=row['strike']
            if bar.timestamp.date()!=self.day or not float(strike).is_integer():
                raise ValueError('Unexpected Nifty rolling date or strike')
            if self.sources.get((strike,kind))=='dhan_fixed_contract':continue
            identity=(bar.timestamp,strike,kind)
            if identity in self.bars and self.bars[identity]!=bar:
                raise ValueError(f'Conflicting Dhan prices for {strike:g} {kind} at {bar.timestamp:%H:%M}')
            self.bars[identity]=bar
            self.offsets.setdefault((bar.timestamp,kind),{})[offset]=strike
        if fresh:self.data.store.put('nifty_rolling_lane',key,rows)
        self.loaded.add((kind,offset))

    def bar(self,stamp,strike,kind):
        if stamp.date()!=self.day:raise ValueError('Option minute outside replay session')
        contract=self.contract(strike,kind)
        identity=(stamp,strike,kind)
        if not self.fixed(strike,kind,contract) and identity not in self.bars:
            # The lane is only a search hint. Accept an observation solely by
            # actual returned strike and timestamp, never by rolling ATM label.
            hint=(strike-self.spot[stamp].open)/50
            while identity not in self.bars:
                available=[i for i in range(-10,11) if (kind,i) not in self.loaded]
                samples=self.offsets.get((stamp,kind),{})
                if samples:
                    offset,actual=min(samples.items(),key=lambda x:abs(x[1]-strike))
                    hint=offset+(strike-actual)/50
                    if (offset==-10 and actual>strike) or (offset==10 and actual<strike):break
                if not available:break
                self.lane(kind,min(available,key=lambda n:abs(n-hint)))
            # One bounded refresh of the best cached lane for a missing timestamp.
            # Never replace an observed price or use the next available minute.
            if identity not in self.bars and identity not in self.supplement and self.cached_lanes:
                closest=min(range(-10,11),key=lambda n:abs(n-hint))
                if (kind,closest) in self.cached_lanes and (kind,closest) not in self.retried:
                    self.retried.add((kind,closest))
                    try:self.lane(kind,closest,refresh=True)
                    except BrokerError as exc:self.retry_error=str(exc)
        bar=self.bars.get(identity)
        extra=self.supplement.get(identity)
        if extra:
            if bar and any(getattr(extra,k)!=getattr(bar,k) for k in ('open','high','low','close')):
                raise ValueError(f'CSV conflicts with Dhan for {strike} {kind} at {stamp:%H:%M} IST')
            if not bar:
                self.used[identity]=extra.model_dump(mode='json')
                return extra
        if not bar:
            first=min((t for t,k,c in self.bars if (k,c)==(strike,kind)),default=None)
            self.missing[identity]=dict(timestamp=stamp.isoformat(),strike=strike,option_type=kind,
                expiry=str(self.expiry),lot_size=self.lot_size,exchange_contract_id=contract['exchange_contract_id'],
                first_available=first.isoformat() if first else None)
            raise MissingPremium(f'Missing exact {self.expiry} {strike} {kind} at {stamp:%H:%M} IST')
        return OptionBar(**bar.model_dump(),strike=strike,option_type=kind,expiry=self.expiry,lot_size=contract['lot_size'])


def run_range(data,broker,start,end,s,progress,cancel,supplement_csv=None,*,allow_entry_delay=False,use_intraday_gap_range=False):
    supplements=parse_supplement(supplement_csv,start,end)
    def read(key,fetch,day=None):
        return data.read(data.chunk(key,fetch,cancel),day)

    def minutes(day):
        return read(f'v1:NIFTY:minute:{day}:{day}',lambda:broker().spot_history(day),day)

    progress(0,1,'Loading Nifty daily trading sessions')
    prefix=start-timedelta(days=20)
    daily=read(f'v1:NIFTY:daily:{prefix}:{end}',lambda:broker().daily(prefix,end+timedelta(days=1)))
    dates=sorted(b.timestamp.date() for b in daily if start<=b.timestamp.date()<=end)
    if not dates:raise ValueError('No completed Nifty trading sessions returned for this range')
    if len(set(dates))!=len(dates):raise ValueError('Duplicate Nifty daily session')
    if set(supplements)-set(dates):raise ValueError("Supplement includes a day outside returned Nifty sessions")
    sessions=[]
    for i,day in enumerate(dates):
        if cancel():raise ValueError('Backtest cancelled')
        progress(i,len(dates),f'Checking NSE expiry and Nifty premiums for {day}')
        meta={}
        try:
            previous=previous_candle(daily,day).timestamp.date()
            contracts=SessionOptions(data,broker,day,previous,[],cancel)
            meta=dict(expiry=str(contracts.expiry),lot_size=contracts.lot_size,
                      catalog=contracts.master,history_source=contracts.source)
            contracts.set_supplement(supplements.get(day,{}))
            spot=minutes(day)
            if not spot:raise ValueError(f'No Nifty minutes returned on trading day {day}')
            contracts.spot={b.timestamp:b for b in spot}
            lookback=day-timedelta(days=20)
            recent=[b for b in daily if lookback<=b.timestamp.date()<=day]
            dataset=Dataset(name=f'Nifty {day}',source='dhan_rolling',spot=spot,daily=recent,options=[])
            result=run(dataset,s,cancel=cancel,prior_loader=lambda p:minutes(p.timestamp.date()),
                       futures_loader=lambda days:daily_series(data.store,broker,days),contracts=contracts,
                       allow_entry_delay=allow_entry_delay,reconciliation_store=data.store,use_intraday_gap_range=use_intraday_gap_range)
            session=result['sessions'][0]
            meta['history_source']=contracts.source
            if contracts.used:meta['supplemental_premiums']=list(contracts.used.values())
            if contracts.missing and session['reason'].startswith('Missing exact '):
                missing=sorted(contracts.missing.values(),key=lambda x:x['timestamp'])
                meta['missing_premiums']=missing
                times=', '.join(m['timestamp'][11:16] for m in missing)
                first=missing[0].get('first_available')
                m=missing[0]
                session['reason']=f"Missing exact {m['expiry']} {m['strike']} {m['option_type']} at {times} IST"
                if first:session['reason']+=f". First available candle {first[11:16]} IST."
                if contracts.retry_error:session['reason']+=f" Refresh failed: {contracts.retry_error}"
            # Diagnostics must not affect the real contract or missing-price report.
            if needs_premium_swing(s):
                for v in session.get('signal',{}).get('virtual_reversals',[]):
                    v['premium']=virtual_premium(v,s,lambda t,k,c:(contracts.expiry,contracts.bar(t,k,c)))
                    if cancel():raise ValueError('Backtest cancelled')
        except (ValueError,RuntimeError) as exc:
            if cancel():raise
            session=dict(date=str(day),status='incomplete',pnl=None,trades=[],reason=str(exc))
        sessions.append(dict(session,**meta))
        progress(i+1,len(dates),f'{day} - {session["status"]}')
    result=summarize(sessions,s,f'Nifty {start} to {end}','NSE pre-open contracts / Dhan')
    result['use_intraday_gap_range']=use_intraday_gap_range
    if use_intraday_gap_range:result['dataset_name']+=' | Regular-session gap retracements'
    if allow_entry_delay:
        result.update(allow_entry_delay=True,delayed_entries=sum(bool(t.get('entry_delay_minutes')) for d in sessions for t in d['trades']))
    result.update(start=str(start),end=str(end),resolved_sessions=sum('expiry' in d for d in sessions),calendar='Dhan Nifty daily candles',
                  coverage='partial' if result['metrics']['incomplete'] else 'complete')
    if not result['metrics']['trades'] and not result['metrics']['incomplete']:
        result['metrics'].update(net_pnl=0.,max_drawdown=0.)
    return result
