"""Session-dated NSE MII contract masters; never substitute today's metadata."""
import csv
import gzip
import hashlib
import io
from datetime import datetime,timedelta,date,time
from email.utils import parsedate_to_datetime
from decimal import Decimal,InvalidOperation
from pathlib import Path
from uuid import uuid4
import httpx
from .models import IST


def nse_date(value):
    # NSE contract timestamps use seconds since 1980-01-01, not Unix epoch.
    number=Decimal(value)
    if not number.is_finite() or number!=int(number) or number<=0:raise ValueError('Invalid NSE date')
    return (datetime(1980,1,1)+timedelta(seconds=int(number))).date()


def number(value,name,integer=False):
    n=Decimal(value)
    if not n.is_finite() or n<=0 or (integer and n!=int(n)):raise ValueError('Invalid '+name)
    return int(n) if integer else n


def parse_contract_master(content,day,symbols,instrument='OPTSTK'):
    with gzip.GzipFile(fileobj=io.BytesIO(content)) as stream:raw=stream.read(100_000_001)
    if len(raw)>100_000_000:raise ValueError('Historical contract master exceeds size limit')
    reader=csv.DictReader(io.StringIO(raw.decode('utf-8-sig')))
    needed={'FinInstrmId','UndrlygFinInstrmId','FinInstrmNm','TckrSymb','XpryDt','StrkPric','OptnTp','NewBrdLotQty','BidIntrvl','StartDt','PrtdToTrad','DelFlg'}
    if not needed.issubset(reader.fieldnames or []):raise ValueError('Unrecognized NSE historical contract-master schema')
    rows={};errors={}
    for row in reader:
        symbol=row['TckrSymb'].strip()
        if symbol not in symbols or row['FinInstrmNm'].strip()!=instrument:continue
        try:
            # A file accidentally returned for a later session must not pass.
            record=row.get('StockRcrdDt','').strip()
            if record and record!='0' and nse_date(record)>day:
                raise ValueError('Historical master contains records updated after the requested session')
            expiry=nse_date(row['XpryDt'])
            if expiry<day or nse_date(row['StartDt'])>day:continue
            # PrtdToTrad is not a Boolean trading-permission flag. Retain it
            # as metadata; replay still requires actual premium observations.
            if row['DelFlg'].strip()!='N':continue
            if row['OptnTp'].strip() not in ('CE','PE'):raise ValueError('Invalid option type')
            if instrument=='OPTSTK' and expiry>day+timedelta(days=370):raise ValueError('Unexpected stock-option expiry horizon')
            if instrument=='OPTIDX' and expiry>day+timedelta(days=90):continue
            # NSE StrkPric and BidIntrvl are in paise, unlike Dhan's prices.
            strike=float(number(row['StrkPric'],'strike')/100)
            normalized=dict(symbol=symbol,underlying_security_id=str(number(row['UndrlygFinInstrmId'],'underlying ID',True)),
                exchange_contract_id=str(number(row['FinInstrmId'],'contract ID',True)),expiry=str(expiry),strike=strike,
                option_type=row['OptnTp'].strip(),lot_size=number(row['NewBrdLotQty'],'lot size',True),
                tick_size=float(number(row['BidIntrvl'],'tick size')/100),instrument=instrument,exchange_segment='NSE_FNO',
                exchange_trading_flag=row['PrtdToTrad'].strip())
            key=(symbol,str(expiry),strike,normalized['option_type'])
            if key in rows and rows[key]!=normalized:raise ValueError('Conflicting duplicate historical contract')
            rows[key]=normalized
        except (ValueError,InvalidOperation,OverflowError) as exc:
            errors[symbol]=str(exc)
    if not rows and not errors:raise ValueError(f'Historical master has no {instrument} contracts for this universe/session')
    return dict(rows=list(rows.values()),issues=errors)


class HistoricalStockContractMaster:
    instrument='OPTSTK'
    def __init__(self,store,symbols,cancel=lambda:False,progress=lambda *a:None):
        self.store=store;self.symbols=set(symbols);self.cancel=cancel;self.progress=progress
        self.days={};self.failures={};self.summaries=[]

    def fetch(self,day):
        name=f'NSE_FO_contract_{day:%d%m%Y}.csv.gz';last='Unavailable'
        for host in ('nsearchives.nseindia.com','archives.nseindia.com'):
            if self.cancel():raise ValueError('Historical contract download cancelled')
            url=f'https://{host}/content/fo/{name}'
            try:
                response=httpx.get(url,timeout=15,headers={'User-Agent':'Mozilla/5.0','Accept':'application/gzip, */*'},follow_redirects=False)
                response.raise_for_status()
                if len(response.content)>20_000_000:raise ValueError('Compressed contract master exceeds size limit')
                modified=parsedate_to_datetime(response.headers.get('last-modified',''))
                if modified.tzinfo is None:raise ValueError('NSE snapshot publication time has no timezone')
                return response.content,url,modified.isoformat()
            except httpx.HTTPError as exc:last=f'HTTP {exc.response.status_code}' if isinstance(exc,httpx.HTTPStatusError) else type(exc).__name__
        if last=='HTTP 404':raise FileNotFoundError(f'No NSE contract snapshot dated {day}')
        raise ValueError(f'NSE historical contract master unavailable for {day} ({last})')

    def parse_snapshot(self,content,day,digest):
        return parse_contract_master(content,day,self.symbols,self.instrument)

    def prepare(self,day,previous_session=None):
        if day in self.days or day in self.failures:return
        if self.cancel():raise ValueError('Historical contract download cancelled')
        try:
            root=self.store.root/'historical-contracts';root.mkdir(exist_ok=True)
            opening=datetime.combine(day,time(9,15),IST)
            self.progress(0,1,f'Loading pre-open NSE contract master for the full universe: {day}')
            # When the trading calendar is known, require the previous session's
            # EOD file. A stale file may omit a new strike or a changed expiry.
            candidates=[previous_session] if previous_session else [day-timedelta(days=i) for i in range(11)]
            for file_day in candidates:
                path=root/f'NSE_FO_contract_{file_day:%d%m%Y}.csv.gz'
                manifest=self.store.get('historical_contract_source',str(file_day));content=None
                if manifest and manifest.get('published_at') and path.exists():
                    candidate=path.read_bytes()
                    if hashlib.sha256(candidate).hexdigest()==manifest['sha256']:content=candidate
                if content is None:
                    try:content,url,published=self.fetch(file_day)
                    except FileNotFoundError:continue
                    manifest=dict(master_date=str(file_day),published_at=published,url=url,sha256=hashlib.sha256(content).hexdigest())
                    if not content.startswith(b'\x1f\x8b'):raise ValueError('NSE historical response is not a gzip contract master')
                    if self.cancel():raise ValueError('Historical contract download cancelled')
                    temp=path.with_suffix('.'+uuid4().hex+'.tmp')
                    try:temp.write_bytes(content);temp.replace(path)
                    finally:
                        if temp.exists():temp.unlink()
                    self.store.put('historical_contract_source',str(file_day),manifest)
                # The EOD file often contains the NEXT session's contract set.
                # Do not let it remove expiry-day contracts from an earlier trade.
                if datetime.fromisoformat(manifest['published_at'])>=opening:continue
                parsed=self.parse_snapshot(content,day,manifest["sha256"])
                manifest=dict(manifest,session=str(day))
                break
            else:raise ValueError(f'No verified pre-open NSE contract master for {day} (prior session {previous_session or "unavailable"})')
            self.days[day]=dict(parsed,**manifest)
            present={r['symbol'] for r in parsed['rows']}
            self.summaries.append(dict(manifest,contracts=len(parsed['rows']),symbols_available=sorted(present),
                symbols_missing=sorted(self.symbols-present),issues=parsed['issues']))
        except (ValueError,OSError,EOFError,UnicodeError) as exc:
            if self.cancel():raise
            self.failures[day]=str(exc)
            self.summaries.append(dict(session=str(day),error=str(exc)))

    def resolve(self,selected,day,spot,kind,series,expected_expiry=None):
        self.prepare(day);symbol=selected['symbol']
        label=f'{symbol} {kind}, session {day}, monthly series {series}'
        if day in self.failures:raise ValueError(f'Missing historical metadata for {label}: {self.failures[day]}')
        master=self.days[day]
        if symbol in master['issues']:raise ValueError(f'Invalid historical metadata for {label}: {master["issues"][symbol]}')
        rows=[r for r in master['rows'] if r['symbol']==symbol and r['underlying_security_id']==str(selected['security_id'])]
        expiries=sorted({r['expiry'] for r in rows})
        if not 1<=series<=len(expiries):raise ValueError(f'Missing historical expiry for {label}; no substitute stock/expiry used')
        expiry=expiries[series-1]
        if expected_expiry and str(expected_expiry)!=expiry:
            raise ValueError(f'Historical expiry mismatch for {label}: master resolves {expiry}, requested {expected_expiry}')
        choices=[r for r in rows if r['expiry']==expiry and r['option_type']==kind]
        if not choices:raise ValueError(f'Missing historical option contracts for {label}, expiry {expiry}')
        chosen=min(choices,key=lambda r:(abs(r['strike']-spot),r['strike']))
        return dict(chosen,metadata_basis='NSE_SESSION_CONTRACT_MASTER',master_session=str(day),
            master_date=master['master_date'],master_published_at=master['published_at'],
            master_source=master['url'],master_sha256=master['sha256'],atm_reference=spot,atm_tie_rule='lower_strike')


class NiftyContractMaster(HistoricalStockContractMaster):
    instrument='OPTIDX'

    def selected(self, day, previous_session, requested):
        """Resolve an explicit expiry against all pre-open listings, not the near-only cache."""
        class Listed(HistoricalStockContractMaster):
            instrument='OPTIDX'

        catalog=Listed(self.store, ['NIFTY'], self.cancel)
        catalog.prepare(day, previous_session)
        if day in catalog.failures:raise ValueError(catalog.failures[day])
        master=catalog.days[day]
        if master['issues']:raise ValueError(f"Invalid Nifty master: {master['issues']}")
        rows=[r for r in master['rows'] if r['symbol']=='NIFTY' and r['underlying_security_id']=='26000']
        expiries=sorted({r['expiry'] for r in rows})
        if str(requested) not in expiries:
            raise ValueError(f'NSE pre-open catalog has no Nifty expiry {requested} on {day}')
        contracts={(r['strike'],r['option_type']):r for r in rows if r['expiry']==str(requested)}
        if {k[1] for k in contracts}!={'CE','PE'} or len({r['lot_size'] for r in contracts.values()})!=1:
            raise ValueError(f'Incomplete or inconsistent NSE contracts for expiry {requested}')
        self.summaries.extend(catalog.summaries)
        return expiries.index(str(requested))+1, contracts

    def parse_snapshot(self,content,day,digest):
        # Only reuse a parsed catalog after checking publication time and raw file hash.
        key=f'v1:{day}:{digest}'
        cached=self.store.get('nifty_near_catalog',key)
        if cached is not None:return cached
        parsed=parse_contract_master(content,day,{'NIFTY'},self.instrument)
        rows=[r for r in parsed['rows'] if r['underlying_security_id']=='26000']
        if rows and not parsed['issues']:
            nearest=min(r['expiry'] for r in rows)
            parsed['rows']=[r for r in rows if r['expiry']==nearest]
            self.store.put('nifty_near_catalog',key,parsed)
        return parsed

    def nearest(self,day,previous_session):
        self.prepare(day,previous_session)
        if day in self.failures:raise ValueError(self.failures[day])
        master=self.days[day]
        if master['issues']:raise ValueError(f"Invalid Nifty master: {master['issues']}")
        # NSE's index token differs from Dhan's spot ID 13.
        rows=[r for r in master['rows'] if r['symbol']=='NIFTY' and r['underlying_security_id']=='26000']
        if not rows:raise ValueError(f'No Nifty contracts in pre-open NSE file for {day}')
        expiry=min(date.fromisoformat(r['expiry']) for r in rows)
        if expiry>day+timedelta(days=7):raise ValueError(f'Cannot verify nearest Nifty weekly expiry for {day}')
        contracts={(r['strike'],r['option_type']):r for r in rows if r['expiry']==str(expiry)}
        if {k[1] for k in contracts}!={'CE','PE'}:raise ValueError('Incomplete Nifty expiry catalog')
        if len({r['lot_size'] for r in contracts.values()})!=1:
            raise ValueError(f'Inconsistent historical Nifty lot size for {expiry}')
        return expiry,contracts
