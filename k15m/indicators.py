"""
Pure math helpers: rolling returns, EMAs, correlation and bar building.

Everything here is deterministic and side-effect free so the setup/filter
logic can be unit tested and replayed offline.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, List, Optional, Sequence, Tuple


@dataclass(frozen=True)
class Tick:
    """A single underlying-price observation."""

    ts: float  # epoch seconds
    price: float


class PriceSeries:
    """
    An in-memory time series of the underlying price (Pyth feed).

    Keeps a bounded deque of ticks and answers the questions the setups
    need: "what was the price N seconds ago", "what is the bounce off the
    low of the last minute", "is the feed stale".
    """

    def __init__(self, maxlen: int = 500_000) -> None:
        self._ticks: Deque[Tick] = deque(maxlen=maxlen)

    # ------------------------------------------------------------------ IO
    def add(self, ts: float, price: float) -> None:
        if price is None or price <= 0:
            return
        # Ticks can arrive slightly out of order over the wire; keep it sorted.
        if self._ticks and ts < self._ticks[-1].ts:
            self._ticks.append(Tick(ts, price))
            self._ticks = deque(sorted(self._ticks, key=lambda t: t.ts))
        else:
            self._ticks.append(Tick(ts, price))

    def extend(self, ticks) -> None:
        for ts, price in ticks:
            self.add(ts, price)

    def __len__(self) -> int:  # pragma: no cover - trivial
        return len(self._ticks)

    @property
    def ticks(self) -> List[Tick]:
        return list(self._ticks)

    # ------------------------------------------------------------- queries
    def last(self) -> Optional[Tick]:
        return self._ticks[-1] if self._ticks else None

    def last_price(self) -> Optional[float]:
        tick = self.last()
        return tick.price if tick else None

    def last_ts(self) -> Optional[float]:
        tick = self.last()
        return tick.ts if tick else None

    def price_at_or_before(self, ts: float) -> Optional[float]:
        """Most recent price with tick time <= ts (None if we have no history)."""
        found = None
        for tick in self._ticks:
            if tick.ts <= ts:
                found = tick.price
            else:
                break
        return found

    def min_since(self, ts: float, until: Optional[float] = None) -> Optional[float]:
        vals = [t.price for t in self._ticks if t.ts >= ts and (until is None or t.ts <= until)]
        return min(vals) if vals else None

    def max_since(self, ts: float, until: Optional[float] = None) -> Optional[float]:
        vals = [t.price for t in self._ticks if t.ts >= ts and (until is None or t.ts <= until)]
        return max(vals) if vals else None

    def pct_change(self, window_s: float, now: float) -> Optional[float]:
        """
        Percent change of the price over the last `window_s` seconds.

        Returns None when there is not enough history to measure the window
        (we must never silently treat "no data" as "0% move").

        The "current" price is the newest tick at or before `now`, so a
        replay never looks into the future.
        """
        past = self.price_at_or_before(now - window_s)
        current = self.price_at_or_before(now)
        if current is None:
            current = self.last_price()
        if past is None or current is None or past <= 0:
            return None
        return (current - past) / past * 100.0

    def stale_seconds(self, now: float) -> Optional[float]:
        ts = self.last_ts()
        return None if ts is None else max(0.0, now - ts)

    # ---------------------------------------------------------------- bars
    def bars(self, bucket_s: float, count: int = 400, now: Optional[float] = None) -> List[Tuple[float, float]]:
        """
        Aggregate ticks into fixed-size buckets -> [(bucket_start_ts, close)].

        Only fully closed buckets are returned, so the newest bar never
        changes underneath a running EMA.
        """
        if not self._ticks:
            return []
        last_ts = self._ticks[-1].ts if now is None else now
        closed: Dict[int, float] = {}
        for tick in self._ticks:
            b = int(tick.ts // bucket_s)
            # A bucket is closed once the next bucket has started.
            if b * bucket_s + bucket_s <= last_ts:
                closed[b] = tick.price
        keys = sorted(closed)[-count:]
        return [(float(k * bucket_s), closed[k]) for k in keys]


# ------------------------------------------------------------------ EMAs
def ema(values: Sequence[float], span: int) -> Optional[float]:
    """Exponential moving average; None when there is not enough data."""
    if len(values) < span or span <= 0:
        return None
    k = 2.0 / (span + 1.0)
    out = sum(values[:span]) / span  # seed with SMA
    for v in values[span:]:
        out = v * k + out * (1 - k)
    return out


def trend_from_bars(
    bars: Sequence[Tuple[float, float]],
    fast_span: int,
    slow_span: int,
    flat_band_pct: float = 0.02,
) -> str:
    """
    Higher-timeframe trend from a bar series.

    Returns "up", "down", "flat" or "unknown" (not enough history).
    """
    closes = [c for _, c in bars]
    fast = ema(closes, fast_span)
    slow = ema(closes, slow_span)
    if fast is None or slow is None or slow == 0:
        return "unknown"
    diff_pct = (fast - slow) / slow * 100.0
    if diff_pct > flat_band_pct:
        return "up"
    if diff_pct < -flat_band_pct:
        return "down"
    return "flat"


# ----------------------------------------------------------- correlation
def minute_returns(series: PriceSeries, lookback_minutes: int, now: float) -> List[float]:
    """Close-to-close 1-minute returns for the last `lookback_minutes` minutes."""
    start = now - lookback_minutes * 60
    per_minute: Dict[int, float] = {}
    for tick in series.ticks:
        if tick.ts >= start:
            per_minute[int(tick.ts // 60)] = tick.price
    if len(per_minute) < 3:
        return []
    keys = sorted(per_minute)
    out: List[float] = []
    for prev, cur in zip(keys, keys[1:]):
        p0, p1 = per_minute[prev], per_minute[cur]
        if p0 > 0:
            out.append((p1 - p0) / p0)
    return out


def pearson(xs: Sequence[float], ys: Sequence[float]) -> Optional[float]:
    """Pearson correlation; None if undefined (too few samples / zero variance)."""
    n = min(len(xs), len(ys))
    if n < 3:
        return None
    xs, ys = xs[-n:], ys[-n:]
    mx = sum(xs) / n
    my = sum(ys) / n
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None
    r = sxy / math.sqrt(sxx * syy)
    return max(-1.0, min(1.0, r))


def correlation(a: PriceSeries, b: PriceSeries, lookback_minutes: int, now: float) -> Optional[float]:
    """Correlation of the two underlying return series (None if undefined)."""
    return pearson(minute_returns(a, lookback_minutes, now), minute_returns(b, lookback_minutes, now))
