"""Bounded, process-local timings. Events contain no orders, credentials or quotes."""
import asyncio
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from fastapi import WebSocket, WebSocketDisconnect
from datetime import datetime,timedelta
from .models import IST,now_ist


class Monitor:
    def __init__(self):
        self.lock=threading.Lock()
        self.samples=defaultdict(lambda:deque(maxlen=256))
        self.listeners=set()
        self.connected=False
        self.account_at=None
        self.exchange_at=None
        self.last_tick=None
        self.subscriptions=0
        self.last_publish=0.

    def record(self,name,value):
        with self.lock:
            self.samples[name].append(round(value,3))

    @contextmanager
    def measure(self,name):
        start=time.perf_counter()
        try:
            yield
        finally:
            self.record(name,1000*(time.perf_counter()-start))

    def publish(self,kind):
        with self.lock:
            for loop,queue in self.listeners:
                def send(q=queue):
                    if not q.full():q.put_nowait(kind)
                try:loop.call_soon_threadsafe(send)
                except RuntimeError:pass

    def exchange_fill(self,value,sent,observed):
        # Keep the reported timestamp separate from local detection latency.
        # Do not infer millisecond precision from a whole-second exchange time.
        if not value:return
        try:
            stamp=datetime.fromisoformat(str(value))
            stamp=stamp.astimezone(IST) if stamp.tzinfo else stamp.replace(tzinfo=IST)
            if sent.replace(microsecond=0)<=stamp<=observed+timedelta(seconds=1):
                self.exchange_at=stamp.isoformat()
                return self.exchange_at
        except (TypeError,ValueError,OverflowError):pass

    def tick(self,now,stamp):
        self.last_tick=now
        self.record('tick',1000*(now-stamp).total_seconds())
        if time.monotonic()-self.last_publish>=1:
            self.last_publish=time.monotonic()
            self.publish('metrics')

    def snapshot(self):
        with self.lock:
            samples={key:list(values) for key,values in self.samples.items()}
        return dict(connected=self.connected,subscriptions=self.subscriptions,account_at=self.account_at,exchange_at=self.exchange_at,
            last_tick=self.last_tick.isoformat() if self.last_tick else None,
            stats={key:dict(last=v[-1],p95=sorted(v)[len(v)-1-len(v)//20],count=len(v))
                   for key,v in samples.items() if v})


def register_updates(app,store,auth):
    monitor=store.monitor

    @app.websocket('/api/updates')
    async def updates(ws:WebSocket):
        # WebSockets bypass HTTP middleware. Enforce the same local account here.
        origin=ws.headers.get('origin','')
        token=ws.cookies.get('condor_session')
        if (ws.url.hostname not in ('localhost','127.0.0.1','::1','testserver')
                or ws.client is None or ws.client.host not in ('127.0.0.1','::1','localhost','testclient')
                or origin not in ('http://'+ws.headers.get('host',''),'https://'+ws.headers.get('host',''))
                or not await asyncio.to_thread(auth.valid,token)):
            await ws.close(code=1008)
            return
        await ws.accept()
        queue=asyncio.Queue(maxsize=128)
        listener=asyncio.get_running_loop(),queue
        with monitor.lock:monitor.listeners.add(listener)
        receiver=asyncio.create_task(ws.receive())
        waiting=None
        try:
            changes={'ready'}
            last_minute=now_ist().minute
            while not receiver.done():
                if not await asyncio.to_thread(auth.valid,token):
                    await ws.close(code=1008)
                    return
                await ws.send_json(dict(changes=sorted(changes),health=monitor.snapshot()))
                now=now_ist()
                left=60-now.second-now.microsecond/1e6
                waiting=asyncio.create_task(queue.get())
                await asyncio.wait((waiting,receiver),return_when=asyncio.FIRST_COMPLETED,timeout=min(10,left+.03))
                if not waiting.done():waiting.cancel()
                changes={waiting.result()} if waiting.done() and not waiting.cancelled() else set()
                if changes:await asyncio.sleep(.12)
                while not queue.empty():changes.add(queue.get_nowait())
                now=now_ist()
                if last_minute!=now.minute:
                    last_minute=now.minute
                    changes.add('minute')
        except (WebSocketDisconnect,OSError):
            pass
        finally:
            receiver.cancel()
            if waiting is not None:waiting.cancel()
            with monitor.lock:monitor.listeners.discard(listener)
