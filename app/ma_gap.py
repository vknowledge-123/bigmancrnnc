"""Closed-bar MA Gap Mix for signal research, with no broker or order dependencies.

Calculation adapted from MA Gap Mix © Options360.
This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
If a copy of the MPL was not distributed with this file, obtain one at https://mozilla.org/MPL/2.0/.
"""

from collections import deque
from datetime import timedelta
from typing import Literal

from pydantic import Field, model_validator

from .models import Model
from .nifty_buy_risk import MINUTE, THREE, three_minute

VERSION = 2
MODES = ("existing", "gap", "both", "either", "momentum")
Market = Literal["nifty", "bitcoin", "natural-gas"]


class GapSettings(Model):
    show: bool = True
    arrows: bool = True
    mode: Literal["existing", "gap", "both", "either", "momentum"] = "existing"
    source: Literal["ohlc4", "close", "hl2", "hlc3", "open"] = "ohlc4"
    ema1: bool = True
    fast1: int = Field(9, ge=1, le=499)
    slow1: int = Field(26, ge=2, le=500)
    ema2: bool = True
    fast2: int = Field(20, ge=1, le=499)
    slow2: int = Field(55, ge=2, le=500)
    sma: bool = True
    fast3: int = Field(50, ge=1, le=499)
    slow3: int = Field(200, ge=2, le=500)
    price: bool = True
    length: int = Field(20, ge=1, le=500)
    window: int = Field(3, ge=0, le=30)
    moves: int = Field(2, ge=1, le=20)
    exits: Literal["existing", "atr", "hybrid"] = "existing"
    atr: int = Field(14, ge=1, le=200)
    stop_mult: float = Field(1, ge=0.1, le=50)
    reward: float = Field(4, ge=0.1, le=100)
    trail: bool = False
    limit: int = Field(2, ge=1, le=2)
    confirm_second: bool = True
    units: float = Field(1, gt=0, le=1e7)
    slippage: float = Field(0, ge=0, le=1e5)
    costs: float = Field(0, ge=0, le=1e7)

    @model_validator(mode="after")
    def validate_mix(self):
        if not any((self.ema1, self.ema2, self.sma, self.price)):
            raise ValueError("Enable at least one MA Gap component")
        for enabled, fast, slow in (
            (self.ema1, self.fast1, self.slow1),
            (self.ema2, self.fast2, self.slow2),
            (self.sma, self.fast3, self.slow3),
        ):
            if enabled and fast >= slow:
                raise ValueError("Fast lengths must be shorter than slow lengths")
        return self

    def warmup(self):
        # Have at least one prior complete reading for crosses, plus the momentum lookback.
        return max(
            500, self.slow3 + self.moves if self.sma else 0, self.length + self.moves if self.price else 0
        )


def indicator_bars(rows, nifty):
    if not nifty:
        return rows
    if not rows:
        return []
    opening = rows[0].timestamp.replace(hour=9, minute=15, second=0, microsecond=0)
    index = {b.timestamp: b for b in rows}
    if len(index) != len(rows) or any(b.timestamp != opening + i * MINUTE for i, b in enumerate(rows)):
        raise ValueError("Nifty requires continuous one-minute bars from 09:15")
    return [three_minute(index, opening + i * THREE) for i in range(len(rows) // 3)]


class Mix:
    """Each instance consumes a single ordered stream, including its warm-up."""

    def __init__(self, s, minutes):
        self.s = s
        self.step = timedelta(minutes=minutes)
        self.ema = {}
        self.windows = {}
        self.sums = {}
        self.last = None
        self.atr = None
        self.ranges = []
        self.trend = 0
        self.blend = None
        for n in ([s.fast3, s.slow3] if s.sma else []) + ([s.length] if s.price else []):
            self.windows[n] = deque(maxlen=n)
            self.sums[n] = 0.0
        for n in ([s.fast1, s.slow1] if s.ema1 else []) + ([s.fast2, s.slow2] if s.ema2 else []):
            self.ema[n] = None

    def update(self, b):
        s = self.s
        price = {
            "ohlc4": (b.open + b.high + b.low + b.close) / 4,
            "hl2": (b.high + b.low) / 2,
            "hlc3": (b.high + b.low + b.close) / 3,
            "open": b.open,
            "close": b.close,
        }[s.source]
        for n, old in self.ema.items():
            self.ema[n] = price if old is None else old + (price - old) * 2 / (n + 1)
        for n, q in self.windows.items():
            if len(q) == n:
                self.sums[n] -= q[0]
            q.append(price)
            self.sums[n] += price

        def sma(n):
            return self.sums[n] / n if len(self.windows[n]) == n else None

        def gap(a, b):
            return (a - b) * 100 / b if a is not None and b else None

        parts = []
        if s.ema1:
            parts.append(gap(self.ema[s.fast1], self.ema[s.slow1]))
        if s.ema2:
            parts.append(gap(self.ema[s.fast2], self.ema[s.slow2]))
        if s.sma:
            parts.append(gap(sma(s.fast3), sma(s.slow3)))
        if s.price:
            parts.append(gap(price, sma(s.length)))
        # Pine ATR is Wilder's RMA of true range, initialized with an SMA.
        tr = b.high - b.low if self.last is None else max(b.high, self.last) - min(b.low, self.last)
        self.last = b.close
        if self.atr is None:
            self.ranges.append(tr)
            if len(self.ranges) == s.atr:
                self.atr = sum(self.ranges) / s.atr
        else:
            self.atr += (tr - self.atr) / s.atr
        if None in parts or self.atr is None:
            return None
        blend = sum(parts) / len(parts)
        old = self.blend
        self.blend = blend
        cross = 0
        if old is not None:
            cross = 1 if old <= 0 < blend else -1 if old >= 0 > blend else 0
            change = 1 if blend > old else -1 if blend < old else 0
            self.trend = self.trend + change if change * self.trend > 0 else change
        return dict(
            time=b.timestamp.isoformat(),
            known_at=(b.timestamp + self.step).isoformat(),
            marker=(b.timestamp + self.step - (MINUTE if self.step == THREE else self.step)).isoformat(),
            blend=blend,
            atr=self.atr,
            cross=cross,
            trend=self.trend,
            parts=parts,
            low=b.low,
            high=b.high,
            open=b.open,
            close=b.close,
        )
