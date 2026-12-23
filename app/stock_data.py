"""Immutable universe snapshots and resumable, indexed equity candle storage."""
import csv
import threading
from concurrent.futures import ThreadPoolExecutor
import io
import json
import hashlib
from pathlib import Path
from datetime import date,datetime,timedelta
from uuid import uuid4
from .models import Bar,now_ist
from .strategy import previous_candle


def nifty50_source():
    return json.loads((Path(__file__).parent/'universes'/'nifty50.json').read_text(encoding='utf-8'))


def resolve_nifty50(master):
    source=nifty50_source();rows=[]
    for symbol in source['symbols']:
        matches=[m for m in master if m.get('trading_symbol')==symbol and m.get('series')=='EQ' and m.get('exchange_segment')=='NSE_EQ']
        row=dict(symbol=symbol,series='EQ',isin='',status='unresolved',reason='Exact NSE EQ trading-symbol mapping missing or ambiguous')
        if len(matches)==1 and matches[0].get('isin'):
            row.update(matches[0],symbol=symbol,status='included',reason='')
        rows.append(row)
    return dict(**source,engine='nifty50',created_at=now_ist().isoformat(),rows=rows,total=len(rows),
        included=sum(r['status']=='included' for r in rows),excluded=0,
        unresolved=sum(r['status']=='unresolved' for r in rows),
        membership_note='User-supplied 50-stock snapshot; not reconstructed historical index membership. Pasted prices and percentages are not used for ranking.')


def validate_engine_universe(universe,engine):
    if engine=='stock_options':engine='nifty50'
    if universe.get('engine','stocks')!=engine:raise ValueError('Choose a universe/dataset belonging to this stock engine')
    if engine=='nifty50':
        rows=members(universe)
        if len(rows)!=50 or {r['symbol'] for r in rows}!=set(nifty50_source()['symbols']):
            raise ValueError('Nifty 50 engine requires all 50 symbols from the supplied snapshot')


def parse_universe(text,name,master):
    reader=csv.DictReader(io.StringIO(text.lstrip('\ufeff')))
    if not {'Symbol','Series','ISIN Code'}.issubset(reader.fieldnames or []):raise ValueError('CSV needs Symbol, Series and ISIN Code columns')
    seen={};rows=[]
    for raw in reader:
        symbol=raw['Symbol'].strip().upper();series=raw['Series'].strip().upper();isin=raw['ISIN Code'].strip().upper()
        if not symbol or not isin:raise ValueError('Empty stock symbol or ISIN')
        if symbol in seen:
            if seen[symbol]!=(series,isin):raise ValueError('Conflicting duplicate symbol: '+symbol)
            continue
        seen[symbol]=(series,isin)
        row=dict(symbol=symbol,series=series,isin=isin,company=raw.get('Company Name','').strip(),industry=raw.get('Industry','').strip())
        if series!='EQ':row.update(status='excluded',reason='Only NSE EQ cash stocks are enabled')
        else:
            matches=[m for m in master if m['isin']==isin and m['series']=='EQ']
            if len(matches)!=1:row.update(status='unresolved',reason='NSE EQ ISIN mapping missing or ambiguous')
            else:row.update(matches[0],status='included',reason='')
        rows.append(row)
    if not rows or len(rows)>1000:raise ValueError('Universe must contain 1 to 1000 unique symbols')
    return dict(name=name,created_at=now_ist().isoformat(),rows=rows,total=len(rows),
        included=sum(r['status']=='included' for r in rows),excluded=sum(r['status']=='excluded' for r in rows),
        unresolved=sum(r['status']=='unresolved' for r in rows),source_hash=hashlib.sha256(text.encode()).hexdigest(),
        membership_note='Uploaded universe snapshot, not historical Nifty 500 membership')


def members(universe):
    if universe.get('unresolved'):raise ValueError('Resolve all EQ universe mappings before ranking; competitors cannot be silently omitted')
    result=[r for r in universe['rows'] if r['status']=='included']
    if not result:raise ValueError('Universe has no eligible NSE EQ members')
    if len({r['security_id'] for r in result})!=len(result):raise ValueError('Duplicate equity security IDs in universe')
    return result


class StockData:
    def __init__(self,store):
        self.store=store
        with store.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS stock_bars(chunk TEXT,stamp TEXT,open REAL,high REAL,low REAL,close REAL,volume REAL,PRIMARY KEY(chunk,stamp))')
            db.execute('CREATE TABLE IF NOT EXISTS stock_chunks(id TEXT PRIMARY KEY,request_key TEXT UNIQUE,count INTEGER)')

    def chunk(self,key,fetch,cancel=lambda:False):
        with self.store.db() as db:cached=db.execute('SELECT id FROM stock_chunks WHERE request_key=?',(key,)).fetchone()
        if cached:return cached[0]
        rows=fetch()
        if cancel():raise ValueError('Stock history cancelled; downloaded chunks can be reused')
        stamps=[r.timestamp for r in rows]
        if len(stamps)!=len(set(stamps)):raise ValueError('Duplicate historical stock candle')
        if not rows:raise ValueError('No historical candles returned')
        chunk=uuid4().hex
        records=[(chunk,r.timestamp.isoformat(),r.open,r.high,r.low,r.close,r.volume) for r in rows]
        with self.store.db() as db:
            cached=db.execute('SELECT id FROM stock_chunks WHERE request_key=?',(key,)).fetchone()
            if cached:return cached[0]
            db.executemany('INSERT INTO stock_bars VALUES (?,?,?,?,?,?,?)',records)
            db.execute('INSERT INTO stock_chunks VALUES (?,?,?)',(chunk,key,len(rows)))
        return chunk

    def read(self,chunk,day=None):
        query='SELECT stamp,open,high,low,close,volume FROM stock_bars WHERE chunk=?';args=[chunk]
        if day is not None:query+=' AND stamp>=? AND stamp<?';args += [str(day),str(day+timedelta(days=1))]
        with self.store.db() as db:rows=db.execute(query+' ORDER BY stamp',args).fetchall()
        return [Bar(timestamp=r[0],open=r[1],high=r[2],low=r[3],close=r[4],volume=r[5]) for r in rows]

    def cached_daily(self,prior_day):
        """Only completed daily history for the exact prior Nifty session, keyed by NSE security ID."""
        result={}
        with self.store.db() as db:
            rows=db.execute("""SELECT c.request_key,b.stamp,b.open,b.high,b.low,b.close,b.volume
                FROM stock_chunks c JOIN stock_bars b ON b.chunk=c.id
                WHERE c.request_key LIKE 'v1:%:daily:%' AND b.stamp>=? AND b.stamp<?
                ORDER BY c.rowid""",(str(prior_day),str(prior_day+timedelta(days=1))))
            for key,stamp,o,h,l,c,v in rows:
                sid=key.split(':')[1]
                if sid.isdigit():
                    result[sid]=Bar(timestamp=stamp,open=o,high=h,low=l,close=c,volume=v)
        return result

    def download(self,broker,universe_id,start,end,progress=lambda *a:None,cancel=lambda:False):
        universe=self.store.get('stock_universe',universe_id)
        if not universe:raise ValueError('Stock universe not found')
        validate_engine_universe(universe,universe.get('engine','stocks'))
        stocks=members(universe);prefix=start-timedelta(days=20);refs={};issues=[]
        total=2*len(stocks)+2;done=0
        lock=threading.Lock()
        def get(symbol,kind,fetch,a=start,z=end):
            nonlocal done
            if cancel():raise ValueError('Stock history cancelled; completed chunks retained for retry')
            with lock:progress(done,total,f'{symbol}: {kind}')
            key=f'v1:{symbol}:{kind}:{a}:{z}'
            try:ref=self.chunk(key,fetch,cancel)
            except (ValueError,RuntimeError) as exc:
                if cancel():raise
                with lock:issues.append(dict(symbol=symbol,kind=kind,reason=str(exc)))
                ref=None
            with lock:done+=1
            return ref
        nd=get('NIFTY','daily',lambda:broker.daily(prefix,end+timedelta(days=1)),prefix,end)
        def nifty_minutes():
            result=[]
            if not nd:raise ValueError('Nifty daily calendar unavailable')
            for day in sorted({b.timestamp.date() for b in self.read(nd) if start<=b.timestamp.date()<=end}):
                if cancel():raise ValueError('Cancelled')
                result.extend(broker.spot_history(day))
            return result
        nm=get('NIFTY','minute',nifty_minutes)
        def download_stock(m):
            sid=m['security_id']
            return m['symbol'],dict(daily=get(sid,'daily',lambda sid=sid:broker.equity_daily(sid,prefix,end+timedelta(days=1)),prefix,end),
                minute=get(sid,'minute',lambda sid=sid:broker.equity_history(sid,start,end)))
        # Bounded overlap of validation, SQLite writes and broker reads.
        # The broker's shared history pacer still controls network request starts.
        with ThreadPoolExecutor(max_workers=2,thread_name_prefix='stock-history') as pool:
            refs.update(pool.map(download_stock,stocks))
        issues.sort(key=lambda x:(str(x['symbol']),x['kind']))
        engine=universe.get('engine','stocks')
        label='Nifty 50 stocks' if engine=='nifty50' else 'Stocks'
        result=dict(name=f'{label} {start} / {end}',engine=engine,universe_id=universe_id,universe=universe,start=str(start),end=str(end),
            nifty_daily=nd,nifty_minute=nm,stocks=refs,issues=issues,created_at=now_ist().isoformat(),
            status='complete' if not issues else 'incomplete',source='dhan_equity')
        key=uuid4().hex;self.store.put('stock_dataset',key,result)
        progress(done,total,'Stock history saved; replay validates minute coverage')
        return dict(stock_dataset_id=key,status=result['status'],issues=issues)

    def with_previous_nifty_minutes(self,dataset,broker,cancel=lambda:False):
        """Return enriched replay input; never rewrite an existing dataset."""
        refs=dict(dataset.get('previous_nifty_minutes',{}));daily=self.read(dataset['nifty_daily'])
        sessions=sorted({b.timestamp.date() for b in self.read(dataset['nifty_minute'])})
        for session in sessions:
            previous=previous_candle(daily,session)
            if previous.close<=previous.open:continue
            day=previous.timestamp.date()
            if str(day) not in refs:
                if cancel():raise ValueError('Stock history cancelled')
                def fetch(day=day,previous=previous):
                    from .early_low_context import last_two_hours
                    rows=broker.spot_history(day)
                    last_two_hours(previous,rows)
                    return rows
                refs[str(day)]=self.chunk(f'v1:NIFTY:minute:{day}:{day}',fetch,cancel)
        return dict(dataset,previous_nifty_minutes=refs)

    def with_sector_indices(self,dataset,broker,cancel=lambda:False,progress=lambda *a:None):
        from .sector_sync import completed
        instruments=broker.sector_index_master();refs={}
        nifty=self.read(dataset['nifty_minute'])
        sessions=sorted({b.timestamp.date() for b in nifty})
        total=len(sessions)*len(instruments);done=0
        for day in sessions:
            refs[str(day)]={}
            for sector,item in instruments.items():
                if cancel():raise ValueError('Sector index history cancelled')
                progress(done,total,f"Loading {item['name']} index history: {day}")
                sid=item['security_id'];key=f'v1:INDEX:{sid}:minute:{day}:{day}'
                end=max(b.timestamp for b in nifty if b.timestamp.date()==day)+timedelta(minutes=1)
                def fetch(sid=sid,day=day,end=end,name=item['name']):
                    # Do not make a temporary partial broker response permanent.
                    return completed(broker.index_history(sid,day),end,name)
                refs[str(day)][sector]=self.chunk(key,fetch,cancel)
                done+=1
        return dict(dataset,sector_indices=refs,sector_index_instruments=instruments)

    def day(self,dataset,day):
        if dataset['issues']:raise ValueError('Historical dataset has unresolved download issues; retry the same range')
        stock_rows={};previous={}
        for symbol,refs in dataset['stocks'].items():
            stock_rows[symbol]=self.read(refs['minute'],day)
            previous[symbol]=previous_candle(self.read(refs['daily']),day)
        nifty_daily=self.read(dataset['nifty_daily'])
        previous_nifty=previous_candle(nifty_daily,day)
        prior_day=previous_nifty.timestamp.date()
        prior_ref=dataset.get('previous_nifty_minutes',{}).get(str(prior_day))
        prior_rows=self.read(prior_ref,prior_day) if prior_ref else self.read(dataset['nifty_minute'],prior_day)
        return dict(nifty=self.read(dataset['nifty_minute'],day),previous_nifty=previous_candle(nifty_daily,day),nifty_daily=nifty_daily,
            previous_nifty_minutes=prior_rows,
            sector_indices={sector:self.read(ref,day) for sector,ref in dataset.get('sector_indices',{}).get(str(day),{}).items()},
            sector_index_instruments=dataset.get('sector_index_instruments',{}),
            stocks=stock_rows,previous=previous,members=members(dataset['universe']))
