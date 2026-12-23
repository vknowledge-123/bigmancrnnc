"""Public CoinDCX perpetual futures data. No account or order API."""
import json
import logging
import threading
import time
from datetime import datetime, timedelta

import httpx
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from .models import IST, Bar, now_ist
from .sweep_signals import STEP

PAIR = "B-BTC_USDT"
CHANNEL = PAIR + "_5m-futures"
REST = "https://public.coindcx.com/market_data/candlesticks"
SOCKET = "wss://stream.coindcx.com/socket.io/?EIO=4&transport=websocket"
LOG = logging.getLogger(__name__)


def candle(raw, stamp):
    if stamp % 300:
        raise ValueError("Misaligned CoinDCX five-minute timestamp")
    return Bar(timestamp=datetime.fromtimestamp(stamp, IST),
               **{key:raw[key] for key in ("open","high","low","close","volume")})


def read_range(client, start, end):
    """Fetch a half-open range, at most two UTC days per request."""
    params = dict(pair=PAIR, resolution="5", pcode="f")
    params.update({"from":int(start.timestamp()), "to":int(end.timestamp())-1})
    try:
        response = client.get(REST, params=params)
        if response.status_code == 429:
            raise ValueError("CoinDCX rate limit. Retry after the cooldown.")
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise ValueError("CoinDCX public candle request failed. Retry shortly.") from exc
    try:
        raw = response.json()
        if raw.get("s") != "ok" or not isinstance(raw.get("data"),list):
            raise ValueError
        result = {}
        for item in raw["data"]:
            bar = candle(item, item["time"]/1000)
            if start <= bar.timestamp < end:
                if bar.timestamp in result:
                    raise ValueError
                result[bar.timestamp] = bar
        return result
    except (KeyError, AttributeError, ValueError, TypeError, OverflowError, OSError) as exc:
        raise ValueError("Invalid or duplicate five-minute Bitcoin futures candles from CoinDCX") from exc


def stream_bars(frame):
    event, payload = json.loads(frame[2:])
    if event != "candlestick":
        return
    msg = payload["data"]
    if isinstance(msg,str):
        msg = json.loads(msg)
    if msg.get("channel") != CHANNEL or msg.get("pr") != "futures" or msg.get("pt","LTP") != "LTP":
        return
    for raw in msg["data"]:
        if raw.get("pair") == PAIR and raw.get("duration") == "5m":
            yield candle(raw,raw["open_time"]), raw.get("is_closed") is True


class PublicFeed:
    """One on-demand Socket.IO channel shared by all signed-in tabs."""
    def __init__(self):
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.worker = None
        self.last_use = self.last_tick = 0
        self.connected = False
        self.tick = None
        self.closed = {}

    def snapshot(self):
        with self.lock:
            self.last_use = time.monotonic()
            if not self.stop.is_set() and not (self.worker and self.worker.is_alive()):
                self.worker = threading.Thread(target=self._run, daemon=True, name="BTC-public")
                self.worker.start()
            fresh = self.connected and self.last_use-self.last_tick < 30 and self.tick
            return dict(streaming=bool(fresh), price=self.tick.close if fresh else None,
                        candle_time=self.tick.timestamp if fresh else None)

    def record(self, bar, final, now):
        if bar.timestamp > now or bar.timestamp < now-timedelta(days=1):
            return
        with self.lock:
            if self.tick is None or bar.timestamp >= self.tick.timestamp:
                self.tick = bar
                self.last_tick = time.monotonic()
                self.connected = True
            if final and bar.timestamp+STEP <= now:
                self.closed[bar.timestamp] = bar
                self.closed = {t:v for t,v in self.closed.items() if t >= now-timedelta(days=1)}

    def completed(self, start, end):
        with self.lock:
            return {t:v for t,v in self.closed.items() if start <= t < end}

    def _run(self):
        delay = 1
        while not self.stop.is_set() and time.monotonic()-self.last_use < 60:
            try:
                # Engine.IO v4 text framing for the single public Socket.IO namespace.
                with connect(SOCKET, open_timeout=7, close_timeout=1, ping_interval=None) as ws:
                    if not ws.recv(timeout=7).startswith("0"):
                        raise ValueError("Missing Engine.IO open")
                    ws.send("40")
                    while not self.stop.is_set() and time.monotonic()-self.last_use < 60:
                        frame = ws.recv(timeout=35)
                        if frame == "2":
                            ws.send("3")
                        elif frame.startswith("40"):
                            ws.send("42"+json.dumps(["join",{"channelName":CHANNEL}]))
                        elif frame.startswith(("1","41","44")):
                            break
                        elif frame.startswith("42"):
                            for bar, final in stream_bars(frame):
                                self.record(bar, final, now_ist())
                                delay = 1
            except (WebSocketException, OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
                LOG.info("CoinDCX public stream unavailable (%s), using REST",type(exc).__name__)
            finally:
                with self.lock:
                    self.connected = False
            self.stop.wait(delay)
            delay = min(delay*2,30)

    def close(self):
        self.stop.set()
        if self.worker:
            self.worker.join(timeout=1)
