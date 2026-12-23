"""One session-local Dhan ticker/full stream. REST repairs partial subscriptions."""
import asyncio
import json
import math
import struct
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta
from urllib.parse import urlencode

from .dhan import BrokerError, quote_fresh
from .models import Bar, IST, now_ist
from .nifty_buy_risk import three_minute
from .nifty_futures import reference
from .stock_data import resolve_nifty50
from .stock_options import option_master, select_atm

MINUTE=timedelta(minutes=1)
INDEX=(0,'13')
SEGMENTS=('IDX_I','NSE_EQ','NSE_FNO')


class Stream:
    def __init__(self,broker,store,wake,clock=now_ist):
        self.broker,self.store,self.wake,self.clock=broker,store,wake,clock
        self.monitor=store.monitor
        self.lock=threading.RLock()
        self.stop=threading.Event()
        self.day=clock().date()
        self.touch=time.monotonic()
        self.active=set()
        self.wanted={INDEX}
        self.since={}
        self.latest={}
        self.minutes=defaultdict(dict)
        self.threes=defaultdict(dict)
        self.ticks={}
        self.index_options=[]
        self.stock_options=defaultdict(list)
        self.members=[]
        self.focus=set()
        self.loaded={}
        self.sectors={}
        self.connected=False
        self.secondary_wake=None
        self.last_wake=0.
        self.reconciled=0

    def keep_alive(self):
        self.touch=time.monotonic()

    def start(self):
        for name,fn in [('stream',lambda:asyncio.run(self.run())),('contracts',self.prepare),('preload',self.warm)]:
            threading.Thread(target=fn,name='market-'+name,daemon=True).start()

    def close(self):
        self.stop.set()

    def prepare(self):
        # Independent metadata sources. Failure keeps the REST execution path.
        def index():
            rows=self.broker.master()
            expiry=min(r['expiry'] for r in rows if r['expiry']>=str(self.day))
            self.index_options=[r for r in rows if r['expiry']==expiry]
        def sectors():
            self.sectors=self.broker.sector_index_master()
            self.subscribe((0,r['security_id']) for r in self.sectors.values())
        def future():
            self.subscribe([(2,reference(self.store,self.day)['security_id'])])
        def stocks():
            self.members=[r for r in resolve_nifty50(self.broker.equity_master())['rows'] if r['status']=='included']
            self.subscribe((1,r['security_id']) for r in self.members)
        def derivatives():
            grouped=defaultdict(list)
            for r in option_master(self.broker):
                if r['expiry']>=str(self.day):grouped[str(r['underlying_security_id'])].append(r)
            self.stock_options=grouped
        for task in (index,stocks,sectors,future,derivatives):
            if self.stop.is_set():return
            try:task()
            except (ValueError,RuntimeError,KeyError,OSError,TypeError):
                self.monitor.publish('metadata_delay')

    def subscribe(self,keys):
        with self.lock:self.wanted.update((segment,str(sid)) for segment,sid in keys)

    def nearby(self,spot):
        base=int(spot//100)*100
        return sorted([r for r in self.index_options if base-200<=r['strike']<=base+300 and r['strike']%100==0],
                      key=lambda r:abs(r['strike']-spot))

    def warm(self):
        while not self.stop.wait(.35):
            now=self.clock()
            if self.day!=now.date() or time.monotonic()-self.touch>120:
                self.close()
                return
            with self.lock:quotes=self.latest.copy()
            spot=quotes.get(INDEX)
            if not spot:
                if 556<=now.hour*60+now.minute<930 and time.monotonic()>=self.loaded.get(INDEX,0):
                    try:
                        rows=self.broker.spot_history(self.day)
                        self.seed(INDEX,rows,now)
                        self.loaded[INDEX]=time.monotonic()+60
                    except (ValueError,BrokerError) as exc:
                        self.loaded[INDEX]=time.monotonic()+max(15,getattr(exc,'retry_after',0))
                with self.lock:
                    bars=self.minutes.get(INDEX)
                    if not bars:continue
                    spot={'ltp':bars[max(bars)].close}
            options=self.nearby(spot['ltp'])
            self.subscribe((2,r['security_id']) for r in options)
            if time.monotonic()>=getattr(self,'next_atm',0):
                self.next_atm=time.monotonic()+5
                for member in self.members:
                    sid=member['security_id']
                    q=quotes.get((1,sid))
                    contracts=self.stock_options.get(sid)
                    if not q or not contracts:continue
                    for bias in ('bullish','bearish'):
                        try:row=select_atm(contracts,member,q['ltp'],self.day,bias)
                        except ValueError:continue
                        self.subscribe([(2,row['security_id'])])
            if now.hour*60+now.minute<556 or now.hour*60+now.minute>=930:continue
            targets=[(INDEX,None)]+[((2,r['security_id']),r) for r in options]
            targets.extend(((0,item['security_id']),item) for item in self.sectors.values())
            for key,row in targets:
                if self.loaded.get(key,0)>time.monotonic():continue
                try:
                    if row is None:rows=self.broker.spot_history(self.day)
                    elif key[0]==0:rows=self.broker.index_history(key[1],self.day)
                    else:rows=self.broker.option_history(self.day,row,include_open=True)
                    self.seed(key,rows,now)
                    self.loaded[key]=time.monotonic()+(60 if row is None else 180)
                except (ValueError,BrokerError) as exc:
                    self.loaded[key]=time.monotonic()+max(15,getattr(exc,'retry_after',0))
                break

    def seed(self,key,rows,asof):
        valid={}
        for b in rows:
            if b.timestamp.date()!=self.day or b.timestamp+MINUTE>asof:continue
            if b.timestamp.second or b.timestamp.microsecond or b.timestamp in valid:
                raise ValueError('Duplicate or misaligned market minute')
            valid[b.timestamp]=b
        with self.lock:
            if key==INDEX and any(self.minutes[key].get(t)!=row for t,row in valid.items()):
                self.reconciled+=1
                self.wake.set()
            self.minutes[key].update(valid)
            for stamp in valid:self.aggregate(key,stamp)

    def aggregate(self,key,stamp):
        start=stamp-timedelta(minutes=stamp.minute%3)
        bars=self.minutes[key]
        if all(start+i*MINUTE in bars for i in range(3)):
            self.threes[key][start]=three_minute(bars,start)

    def advance(self,now):
        # A tick in a new minute cannot promote an incomplete subscription.
        published=False
        with self.lock:
            for key,bar in list(self.ticks.items()):
                if bar.timestamp+MINUTE>now:continue
                del self.ticks[key]
                if key not in self.since or bar.timestamp<self.since[key]:continue
                # A stalled stream cannot supply a reliable close. Repair it
                # with REST even if an early tick arrived during the minute.
                last=datetime.fromisoformat(self.latest[key]['time'])
                if (bar.timestamp+MINUTE-last).total_seconds()>5:continue
                self.minutes[key].setdefault(bar.timestamp,bar)
                self.aggregate(key,bar.timestamp)
                if key==INDEX:
                    self.monitor.record('candle',(now-bar.timestamp-MINUTE).total_seconds()*1000)
                    published=True
        if published:
            self.monitor.publish('candle')
            self.wake.set()
            if self.secondary_wake:self.secondary_wake.set()

    def history(self,key,asof,complete=True):
        self.touch=time.monotonic()
        self.advance(asof)
        start=asof.replace(hour=9,minute=15,second=0,microsecond=0)
        end=min(asof.replace(second=0,microsecond=0),start.replace(hour=15,minute=30))
        with self.lock:
            bars={t:b for t,b in self.minutes.get(key,{}).items() if start<=t<end}
        if complete and len(bars)!=(end-start)//MINUTE:return {}
        return bars

    def receive(self,data):
        if not isinstance(data,bytes):return
        offset=0
        now=self.clock()
        if getattr(self,'last_packet_minute',None)!=now.minute:
            self.advance(now)
            self.last_packet_minute=now.minute
        while offset<len(data):
            if len(data)-offset<8:raise ValueError('Short packet')
            code,size,segment,sid=struct.unpack_from('<BHBI',data,offset)
            if size<8 or offset+size>len(data) or code==50:raise ValueError('Feed interrupted')
            packet=data[offset:offset+size]
            offset+=size
            key=(segment,str(sid))
            if key not in self.active or code not in (2,8):continue
            if size!=(16 if code==2 else 162):raise ValueError('Unexpected tick size')
            price=round(struct.unpack_from('<f',packet,8)[0],2)
            epoch=struct.unpack_from('<I',packet,12 if code==2 else 14)[0]
            if not epoch or not math.isfinite(price) or price<=0:continue
            stamp=datetime.fromtimestamp(epoch,IST)
            if stamp.date()!=self.day or not 555<=stamp.hour*60+stamp.minute<930 or not 0<=(now-stamp).total_seconds()<=5:continue
            q=dict(ltp=price,time=stamp.isoformat(),received_at=now.isoformat(),source='websocket')
            if code==8:
                depth=[struct.unpack_from('<IIHHff',packet,62+20*i) for i in range(5)]
                bid=max((v[4] for v in depth if v[0] and math.isfinite(v[4])),default=0)
                ask=min((v[5] for v in depth if v[1] and v[5]>0 and math.isfinite(v[5])),default=0)
                if 0<bid<=ask:q.update(bid=round(bid,2),ask=round(ask,2))
            minute=stamp.replace(second=0,microsecond=0)
            with self.lock:
                if q['time']<self.latest.get(key,{}).get('time',''):continue
                self.latest[key]=q
                if minute>=self.since.get(key,now+MINUTE) and minute+MINUTE>now:
                    bar=self.ticks.get(key)
                    if bar is None or bar.timestamp!=minute:
                        bar=Bar(timestamp=minute,open=price,high=price,low=price,close=price)
                    else:
                        bar=bar.model_copy(update=dict(high=max(price,bar.high),low=min(price,bar.low),close=price))
                    self.ticks[key]=bar
            if key==INDEX or key in self.focus:
                self.monitor.tick(now,stamp)
                if self.focus and time.monotonic()-self.last_wake>.10:
                    self.last_wake=time.monotonic()
                    self.wake.set()

    async def run(self):
        import websockets
        url='wss://api-feed.dhan.co?'+urlencode(dict(version=2,token=self.broker.token,clientId=self.broker.account,authType=2))
        while not self.stop.is_set():
            try:
                async with websockets.connect(url,open_timeout=10,close_timeout=2,ping_interval=20) as ws:
                    self.connected=self.monitor.connected=True
                    while not self.stop.is_set():
                        with self.lock:new=self.wanted-self.active
                        for segment,name in enumerate(SEGMENTS):
                            keys=sorted(k for k in new if k[0]==segment)
                            for i in range(0,len(keys),100):
                                batch=keys[i:i+100]
                                await ws.send(json.dumps(dict(RequestCode=15 if segment==0 else 21,InstrumentCount=len(batch),
                                    InstrumentList=[dict(ExchangeSegment=name,SecurityId=k[1]) for k in batch])))
                                start=self.clock().replace(second=0,microsecond=0)+MINUTE
                                with self.lock:
                                    self.since.update(dict.fromkeys(batch,start))
                                    self.active.update(batch)
                                    self.monitor.subscriptions=len(self.active)
                        try:data=await asyncio.wait_for(ws.recv(),timeout=.15)
                        except asyncio.TimeoutError:data=None
                        now=self.clock()
                        if now.minute!=getattr(self,'last_minute',None):
                            self.advance(now)
                            self.last_minute=now.minute
                        if data:self.receive(data)
            except Exception:
                pass  # never expose a token-bearing URL
            finally:
                self.connected=False
                with self.lock:
                    self.active.clear()
                    self.since.clear()
                    self.latest.clear()
                    self.ticks.clear()
                if self.monitor.connected and getattr(self.broker,'stream',self) is self:
                    self.monitor.connected=False
                    self.monitor.subscriptions=0
            await asyncio.sleep(2)


class EquityView:
    def __init__(self,stream,ids):
        self.stream=stream
        self.ids=set(map(str,ids))
        stream.subscribe((1,sid) for sid in self.ids)

    def quote(self,sid):
        with self.stream.lock:return self.stream.latest.get((1,str(sid)))

    def snapshot(self,asof):
        stream=self.stream
        stream.keep_alive()
        stream.advance(asof)
        with stream.lock:
            return ({sid:stream.latest[1,sid] for sid in self.ids if (1,sid) in stream.latest},
                {(sid,t):bar for sid in self.ids for t,bar in stream.minutes.get((1,sid),{}).items() if t+MINUTE<=asof})

    def close(self):
        self.stream.focus=set()


def candles(b,day,asof):
    stream=b.start_stream(day) if hasattr(b,'start_stream') else getattr(b,'stream',None)
    if stream and stream.day==day:
        ready=stream.history(INDEX,asof)
        if ready:return [ready[k] for k in sorted(ready)]
    rows=b.spot_history(day)
    if stream and stream.day==day:stream.seed(INDEX,rows,asof)
    return rows


def quotes(b,ids=(),age=3,*,exits=False):
    stream=getattr(b,'stream',None)
    if stream and stream.connected and not stream.stop.is_set():
        keys={INDEX}|{(2,str(sid)) for sid in ids}
        stream.subscribe(keys)
        stream.touch=time.monotonic()
        with stream.lock:
            snap={k[1]:stream.latest.get(k) for k in keys}
        now=stream.clock()
        if len(snap)==len(keys) and all(quote_fresh(snap[k[1]],now,age,k!=INDEX) for k in keys):return snap
    try:return b.quotes(ids) if ids else b.quotes()
    except BrokerError:
        # Preserve fresh independent exit observations if one instrument
        # lacks depth. Entry consumers still validate the entire snapshot.
        if exits and stream and stream.connected and not stream.stop.is_set() and ids:
            keys={INDEX}|{(2,str(sid)) for sid in ids}
            with stream.lock:
                partial={k[1]:stream.latest[k] for k in keys if quote_fresh(stream.latest.get(k),stream.clock(),age,False)}
            if partial and '13' not in {str(i) for i in ids}:return partial
        raise
