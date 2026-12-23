"""Independent option Full websocket; REST remains the reconciliation authority."""
import asyncio
import json
import math
import struct
import threading
from datetime import datetime
from urllib.parse import urlencode

from .models import IST, now_ist


class Feed:
    def __init__(self,broker,on_tick):
        self.broker=broker; self.on_tick=on_tick
        self.lock=threading.RLock(); self.stop=threading.Event()
        self.ids=set(); self.latest={}; self.connected=False
        self.thread=threading.Thread(target=lambda:asyncio.run(self.run()),daemon=True,name='nifty-option-feed')
        self.thread.start()

    def subscribe(self,ids):
        with self.lock:
            self.ids=set(map(str,ids))
            self.latest={k:v for k,v in self.latest.items() if k in self.ids}

    def snapshot(self):
        with self.lock:
            return {k:dict(v) for k,v in self.latest.items()}

    def receive(self,data):
        if not isinstance(data,bytes):
            return
        offset=0
        while offset+8<=len(data):
            code,size,segment,sid=struct.unpack_from('<BHBI',data,offset)
            if size<8 or offset+size>len(data):
                raise ValueError('Malformed feed packet')
            packet=data[offset:offset+size]; offset+=size
            if code==50:
                raise ConnectionError('Disconnected')
            if code!=8 or segment!=2:
                continue
            if size!=162:
                raise ValueError('Unexpected Full packet size')
            ltp=struct.unpack_from('<f',packet,8)[0]
            stamp=datetime.fromtimestamp(struct.unpack_from('<I',packet,14)[0],IST)
            if not math.isfinite(ltp) or ltp<=0:
                continue
            now=now_ist()
            if not -2<=(now-stamp).total_seconds()<=30:
                continue
            q=dict(ltp=round(ltp,2),time=stamp.isoformat(),received_at=now.isoformat(),source='websocket')
            bids=[]; asks=[]
            for n in range(5):
                bq,aq,_,_,bid,ask=struct.unpack_from('<IIHHff',packet,62+20*n)
                if bq and math.isfinite(bid) and bid>0: bids.append(round(bid,2))
                if aq and math.isfinite(ask) and ask>0: asks.append(round(ask,2))
            if bids and asks and max(bids)<=min(asks):
                q.update(bid=max(bids),ask=min(asks))
            sid=str(sid)
            with self.lock:
                if sid not in self.ids or q['time']<self.latest.get(sid,{}).get('time',''):
                    continue
                self.latest[sid]=q
            self.on_tick()

    async def run(self):
        import websockets
        url='wss://api-feed.dhan.co?'+urlencode(dict(version=2,token=self.broker.token,clientId=self.broker.account,authType=2))
        while not self.stop.is_set():
            if not self.ids:
                await asyncio.sleep(.2); continue
            try:
                async with websockets.connect(url,open_timeout=10,close_timeout=2,ping_interval=20) as ws:
                    subscribed=set(); self.connected=True
                    while not self.stop.is_set():
                        with self.lock: wanted=set(self.ids)
                        for code,ids in ((22,subscribed-wanted),(21,wanted-subscribed)):
                            if ids:
                                await ws.send(json.dumps(dict(RequestCode=code,InstrumentCount=len(ids),
                                    InstrumentList=[dict(ExchangeSegment='NSE_FNO',SecurityId=s) for s in sorted(ids)])))
                        subscribed=wanted
                        if not wanted: break
                        try:
                            self.receive(await asyncio.wait_for(ws.recv(),timeout=.5))
                        except asyncio.TimeoutError:
                            pass
            except Exception:
                pass  # Never log the token-bearing URL.
            finally:
                self.connected=False
                with self.lock: self.latest.clear()
            for _ in range(20):
                if self.stop.is_set(): return
                await asyncio.sleep(.1)

    def close(self):
        self.stop.set()
