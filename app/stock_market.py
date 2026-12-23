"""All-universe minute candles with explicit connection coverage."""
import asyncio
import json
import math
import struct
import threading
from datetime import datetime,timedelta
from urllib.parse import urlencode
from .models import Bar,IST,now_ist
from .dhan import MarketRateLimit
from .strategy import previous_candle
from .realtime import EquityView,candles


class EquityFeed:
    def __init__(self,broker,ids,clock=now_ist,start=True):
        self.broker=broker;self.ids=set(map(str,ids));self.clock=clock
        self.lock=threading.RLock();self.stop=threading.Event();self.connected=False
        self.since=None;self.candles={};self.latest={};self.invalid=set();self.thread=None
        if start:
            self.thread=threading.Thread(target=lambda:asyncio.run(self.run()),daemon=True,name='stock-universe-feed');self.thread.start()

    def receive(self,data):
        if not isinstance(data,bytes):return
        offset=0
        while offset+8<=len(data):
            code,size,segment,sid=struct.unpack_from('<BHBI',data,offset)
            if size<8 or offset+size>len(data):raise ValueError('Invalid equity packet')
            packet=data[offset:offset+size];offset+=size
            if code==50:raise ConnectionError('Market feed disconnected')
            if code!=8 or segment!=1:continue
            if size!=162:raise ValueError('Unexpected equity Full packet size')
            sid=str(sid)
            if sid not in self.ids:continue
            price=struct.unpack_from('<f',packet,8)[0];stamp=datetime.fromtimestamp(struct.unpack_from('<I',packet,14)[0],IST)
            now=self.clock()
            if not math.isfinite(price) or price<=0 or not -2<=(now-stamp).total_seconds()<=30:continue
            price=round(price,4);minute=stamp.replace(second=0,microsecond=0)
            bids=[];asks=[]
            for n in range(5):
                bq,aq,_,_,bid,ask=struct.unpack_from('<IIHHff',packet,62+20*n)
                if bq and math.isfinite(bid) and bid>0:bids.append(bid)
                if aq and math.isfinite(ask) and ask>0:asks.append(ask)
            with self.lock:
                old=self.latest.get(sid)
                if old and stamp.isoformat()<old['time']:continue
                q=dict(ltp=price,time=stamp.isoformat(),received_at=now.isoformat(),source='websocket')
                if bids and asks and max(bids)<=min(asks):q.update(bid=max(bids),ask=min(asks))
                self.latest[sid]=q
                if self.since is None or minute<self.since or minute in self.invalid:continue
                key=(sid,minute);bar=self.candles.get(key)
                self.candles[key]=Bar(timestamp=minute,open=bar.open if bar else price,high=max(price,bar.high) if bar else price,
                    low=min(price,bar.low) if bar else price,close=price)

    def snapshot(self,asof):
        with self.lock:
            return ({sid:dict(q) for sid,q in self.latest.items()},
                {(sid,stamp):bar.model_copy() for (sid,stamp),bar in self.candles.items() if stamp+timedelta(minutes=1)<=asof and stamp not in self.invalid})

    async def run(self):
        import websockets
        url='wss://api-feed.dhan.co?'+urlencode(dict(version=2,token=self.broker.token,clientId=self.broker.account,authType=2))
        while not self.stop.is_set():
            try:
                async with websockets.connect(url,open_timeout=10,close_timeout=2,ping_interval=20) as ws:
                    ids=sorted(self.ids)
                    for i in range(0,len(ids),100):
                        await ws.send(json.dumps(dict(RequestCode=21,InstrumentCount=len(ids[i:i+100]),
                            InstrumentList=[dict(ExchangeSegment='NSE_EQ',SecurityId=s) for s in ids[i:i+100]])))
                    with self.lock:
                        self.connected=True;self.since=self.clock().replace(second=0,microsecond=0)+timedelta(minutes=1)
                    while not self.stop.is_set():
                        try:self.receive(await asyncio.wait_for(ws.recv(),timeout=.5))
                        except asyncio.TimeoutError:pass
            except Exception:pass # Never log credential-bearing URLs.
            finally:
                with self.lock:
                    self.connected=False;self.latest.clear();self.invalid.add(self.clock().replace(second=0,microsecond=0))
            for _ in range(10):
                if self.stop.is_set():break
                await asyncio.sleep(.2)

    def close(self):self.stop.set()


class StockMarket:
    def __init__(self,broker,members,day,clock=now_ist,daily_cache=None,reconciliation_store=None):
        self.reconciliation_store=reconciliation_store
        self.broker=broker;self.members=members;self.day=day;self.clock=clock
        self.daily_cache=daily_cache
        self.last_throttle=None
        ids=[m['security_id'] for m in members]
        stream=getattr(broker,'stream',None)
        self.feed=EquityView(stream,ids) if stream else EquityFeed(broker,ids,clock,start=bool(members))
        self.lock=threading.RLock();self.stop=threading.Event();self.ready=False;self.error=None;self.message='Loading stock references and minute history'
        self.base={};self.previous={};self.nifty=[];self.last_nifty=None;self.nifty_fetched_at=None
        self.thread=threading.Thread(target=self.warmup,daemon=True,name='stock-market-warmup');self.thread.start()

    def _load(self,fn,*args):
        label=self.message
        while not self.stop.is_set():
            try:
                result=fn(*args)
                self.message=label
                return result
            except MarketRateLimit as exc:
                self.last_throttle=str(exc)
                self.message=f'{label}. {exc} Retrying automatically.'
                if self.stop.wait(exc.retry_after):break
        raise RuntimeError('Market data startup stopped')

    def warmup(self):
        try:
            self.nifty_daily=self._load(self.broker.daily,self.day-timedelta(days=20),self.day)
            self.previous_nifty=previous_candle(self.nifty_daily,self.day)
            prior=self.previous_nifty.timestamp.date()
            if self.reconciliation_store is not None:
                from .nifty_reconciliation import reconcile
                self.message='Checking prior Nifty prices against regular-session minutes'
                try:minutes=self._load(self.broker.spot_history,prior)
                except (ValueError,RuntimeError):minutes=[]
                self.nifty_daily,self.reconciliation=reconcile(self.nifty_daily,self.day,minutes,self.reconciliation_store)
                self.previous_nifty=previous_candle(self.nifty_daily,self.day)
                if self.reconciliation['status']!='incomplete':self.previous_minutes=minutes
            cached=self.daily_cache(prior) if self.members and self.daily_cache else {}
            first_close=datetime.combine(self.day,datetime.min.time(),IST).replace(hour=9,minute=16)
            for i,m in enumerate(self.members):
                if self.stop.is_set():return
                self.message=f'Loading {m["symbol"]}: {i+1}/{len(self.members)}'
                previous=cached.get(str(m['security_id']))
                if previous is None or previous.timestamp.date()!=prior:
                    previous=previous_candle(self._load(self.broker.equity_daily,m['security_id'],self.day-timedelta(days=20),self.day),self.day)
                before=self.clock()
                rows=self._load(self.broker.equity_history,m['security_id'],self.day) if before>=first_close else []
                with self.lock:
                    self.previous[m['symbol']]=previous
                    self.base[m['symbol']]={b.timestamp:b for b in rows if b.timestamp+timedelta(minutes=1)<=before}
            self.ready=True;self.message='Stock market data ready'
        except Exception as exc:self.error=str(exc) if isinstance(exc,(ValueError,RuntimeError)) else 'Stock data warmup failed'

    def context(self,asof):
        if self.error:raise ValueError(self.error)
        if not self.ready:return None
        minute=asof.replace(second=0,microsecond=0)
        if minute<minute.replace(hour=9,minute=16):
            self.message='Waiting for the first completed market minute at 09:16 IST'
            return None
        missing_latest=minute-timedelta(minutes=1) not in {b.timestamp for b in self.nifty}
        retry=missing_latest and (self.nifty_fetched_at is None or (asof-self.nifty_fetched_at).total_seconds()>=1)
        revision=getattr(getattr(self.broker,'stream',None),'reconciled',None)
        if self.last_nifty!=minute or retry or revision!=getattr(self,'revision',None):
            self.revision=revision
            # Never let an unfinished candle become "closed" just because a
            # later chart request or ranking check reads this cached snapshot.
            self.nifty=[b for b in candles(self.broker,self.day,asof)
                        if b.timestamp.date()==self.day and b.timestamp+timedelta(minutes=1)<=asof]
            self.last_nifty=minute;self.nifty_fetched_at=asof
        _,stream=self.feed.snapshot(asof)
        by_id={}
        for (sid,stamp),bar in stream.items():by_id.setdefault(sid,{})[stamp]=bar
        stocks={}
        for m in self.members:
            symbol=m['symbol'];sid=m['security_id']
            with self.lock:rows=dict(self.base[symbol])
            rows={**by_id.get(sid,{}),**rows}
            stocks[symbol]=[b for stamp,b in sorted(rows.items()) if stamp+timedelta(minutes=1)<=asof]
        return dict(nifty=self.nifty,previous_nifty=self.previous_nifty,nifty_daily=self.nifty_daily,
                    reconciliation=getattr(self,'reconciliation',None),stocks=stocks,previous=self.previous,members=self.members)

    def repair(self,context,asof,selected=None,full_window=False):
        """Read-only broker backfill; fail closed if the needed minute is still absent."""
        required=asof.replace(second=0,microsecond=0)-timedelta(minutes=1)
        for m in self.members:
            symbol=m['symbol']
            if selected is not None and symbol!=selected:continue
            stamps={b.timestamp for b in context['stocks'][symbol]}
            needs=required not in stamps or required.replace(hour=9,minute=15) not in stamps
            if selected or full_window:
                cursor=required.replace(hour=9,minute=15)
                while cursor<=required:
                    if cursor not in stamps:needs=True;break
                    cursor+=timedelta(minutes=1)
            if needs:
                before=self.clock();rows=self.broker.equity_history(m['security_id'],self.day)
                with self.lock:
                    self.base[symbol].update({b.timestamp:b for b in rows if b.timestamp+timedelta(minutes=1)<=before})
        return self.context(asof)

    def previous_session_minutes(self):
        if not hasattr(self,'previous_minutes'):
            rows=self.broker.spot_history(self.previous_nifty.timestamp.date())
            # Validate before caching so a temporary partial response can retry.
            from .early_low_context import last_two_hours
            last_two_hours(self.previous_nifty,rows)
            self.previous_minutes=rows
        return self.previous_minutes

    def sector_context(self,context,known,version=2):
        from .sector_indices import indices_for
        from .sector_sync import completed
        stream=getattr(self.broker,'stream',None)
        if not hasattr(self,'sector_instruments'):
            self.sector_instruments=(stream and stream.sectors) or self.broker.sector_index_master()
        if not hasattr(self,'sector_snapshots'):self.sector_snapshots={}
        instruments={sector:self.sector_instruments[sector] for sector,_ in indices_for(version)}
        snapshot_key=(version,known)
        if snapshot_key not in self.sector_snapshots:
            rows={}
            for sector,item in instruments.items():
                key=(0,str(item['security_id']))
                ready=stream.history(key,known) if stream else {}
                if ready:history=[ready[k] for k in sorted(ready)]
                else:
                    history=self.broker.index_history(item['security_id'],known.date())
                    if stream:stream.seed(key,history,known)
                rows[sector]=completed(history,known,item['name'])
            # Only complete, time-aligned snapshots enter the cache.
            self.sector_snapshots[snapshot_key]=rows
        return dict(context,sector_indices=self.sector_snapshots[snapshot_key],sector_index_instruments=instruments)

    def quote(self,sid):
        q=self.feed.quote(sid) if isinstance(self.feed,EquityView) else self.feed.snapshot(self.clock())[0].get(sid)
        from .dhan import quote_fresh
        if q and quote_fresh(q,self.clock(),5):return q
        return self.broker.equity_quotes([sid]).get(sid)

    def close(self):self.stop.set();self.feed.close()
