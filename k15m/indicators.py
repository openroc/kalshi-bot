"""
Pure math helpers: rolling returns, EMAs, correlation and bar building.

Everything here is deterministic and side-effect free so the setup/filter
logic can be unit tested and replayed offline.
"""

from __future__ import annotations

import bisect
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

    A recording does not have every tick the live bot had - the recorder
    downsamples the feed to one tick per second, and the feed's own clock
    runs about a second ahead of the bot's.  Three side channels close
    that gap without changing the live behaviour:

    * ``set_override`` - the newest tick of the live run at one moment
      (the price the live bot actually looked at).  It wins over the
      recorded ticks, so the replay sees the same current price - and
      the same feed age.
    * ``set_window_inputs`` - the two prices a look-back window is
      measured from (the price now and the price at the start of the
      window).  They are the other half of every momentum and dip
      decision.
    * ``set_window_low`` - the lowest tick of a window, so a replay that
      missed the bottom of a dip still knows how low the price went.

    The live run uses the same three calls: it freezes the prices of a
    pass *before* it evaluates the setups, so the setups read exactly the
    numbers that end up in the recording.  A price tick that arrives in
    the middle of an evaluation can no longer change the decision half
    way through.
    """

    def __init__(self, maxlen: int = 500_000) -> None:
        self._ticks: Deque[Tick] = deque(maxlen=maxlen)
        #: (ts, price) of the window lows a replay was told about, sorted.
        self._lows: List[Tuple[float, float]] = []
        #: The newest tick of the live run, when it is known.
        self._override: Optional[Tick] = None
        #: window seconds -> (current price, price at the window start).
        self._window_inputs: Dict[float, Tuple[Optional[float], Optional[float]]] = {}
        #: window seconds -> (price, ts) of the lowest tick of the window.
        self._window_lows: Dict[float, Tuple[float, float]] = {}
        self._maxlen = maxlen

    # ------------------------------------------------------------------ IO
    def add(self, ts: float, price: float) -> None:
        if price is None or price <= 0:
            return
        # Ticks can arrive slightly out of order over the wire; keep it sorted.
        if self._ticks and ts < self._ticks[-1].ts:
            # Rebuild the deque in timestamp order.  The bound has to be
            # re-applied here: a plain deque() would drop the memory limit
            # for the rest of the process' life.  The merged list is sorted
            # first, so the tick that falls out is the oldest one - not
            # whichever tick happened to be at the front before the sort.
            merged = sorted(list(self._ticks) + [Tick(ts, price)], key=lambda t: t.ts)
            self._ticks = deque(merged, maxlen=self._maxlen)
        else:
            self._ticks.append(Tick(ts, price))

    def add_low(self, ts: float, price: float) -> None:
        """
        Remember the lowest tick of a window (replay only).

        The point keeps its own timestamp, so a window query still sees
        the low only when the low really was inside the window.
        """
        if price is None or price <= 0:
            return
        bisect.insort(self._lows, (float(ts), float(price)))
        if len(self._lows) > self._maxlen:
            del self._lows[: len(self._lows) - self._maxlen]

    def set_override(self, ts: float, price: float) -> None:
        """Pin the newest known tick.  See the class docstring."""
        if price is None or price <= 0:
            return
        self._override = Tick(float(ts), float(price))

    def set_window_inputs(
        self,
        window_s: float,
        current: Optional[float],
        past: Optional[float],
    ) -> None:
        """
        Pin the two prices a look-back window is measured from.

        ``pct_change`` uses them instead of looking the prices up in the
        recorded ticks - the recording is sampled once per second and the
        feed's own clock runs ahead of the bot's, so the lookup would
        find a different pair than the live run used.
        """
        self._window_inputs[round(float(window_s), 6)] = (current, past)

    def set_window_low(self, window_s: float, price: float, ts: float = 0.0) -> None:
        """Pin the lowest tick of a look-back window."""
        if price is None:
            return
        self._window_lows[round(float(window_s), 6)] = (float(price), float(ts))

    def clear_pins(self) -> None:
        """Forget the pinned values again (a tick line without prices)."""
        self._override = None
        self._window_inputs.clear()
        self._window_lows.clear()

    def clear_override(self) -> None:
        """Forget the pinned newest tick again."""
        self._override = None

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
        """
        The newest tick - the pinned one wins.

        The pin is the price the live bot had on screen at that moment.
        It wins even when a newer tick was recorded in the meantime: the
        decision was made with the pinned price, so the replay must not
        silently continue with a different one.
        """
        if self._override is not None:
            return self._override
        return self._ticks[-1] if self._ticks else None

    def last_price(self) -> Optional[float]:
        tick = self.last()
        return tick.price if tick else None

    def last_ts(self) -> Optional[float]:
        tick = self.last()
        return tick.ts if tick else None

    def price_at_or_before(self, ts: float) -> Optional[float]:
        """Most recent price with tick time <= ts (None if we have no history)."""
        found = self._point_at_or_before(ts)
        return found.price if found else None

    def _point_at_or_before(self, ts: float) -> Optional[Tick]:
        """The newest tick with tick time <= ts (the point, not the price)."""
        found = None
        # The ticks are sorted, so the first hit from the back is the newest
        # one that is old enough - no need to walk the whole history.
        for tick in reversed(self._ticks):
            if tick.ts <= ts:
                found = tick
                break
        # The pinned tick is deliberately *not* considered here: this lookup
        # is also used to settle an alert at its close time, and that has to
        # be answered from the recorded ticks alone.
        return found

    def min_since(self, ts: float, until: Optional[float] = None) -> Optional[float]:
        """
        The lowest price between `ts` and `until`.

        The window lows a replay was told about count as well: they are
        real points of the live run, and without them a replay could miss
        the bottom of a dip.
        """
        best: Optional[float] = None
        for tick in reversed(self._ticks):
            if until is not None and tick.ts > until:
                continue
            if tick.ts < ts:
                break
            if best is None or tick.price < best:
                best = tick.price
        for low_ts, low_price in reversed(self._lows):
            if until is not None and low_ts > until:
                continue
            if low_ts < ts:
                break
            if best is None or low_price < best:
                best = low_price
        override = self._override
        if override is not None and override.ts >= ts and (
            until is None or override.ts <= until
        ):
            if best is None or override.price < best:
                best = override.price
        # The lowest tick of the window, as the live run saw it.
        if until is not None:
            pinned = self._window_low(round(until - ts, 6))
            if pinned is not None and (best is None or pinned[0] < best):
                best = pinned[0]
        return best

    def _window_low(self, window_s: float) -> Optional[Tuple[float, float]]:
        """
        The pinned low of a window of that length.

        The window length is the difference of two timestamps, so it can
        be a hair off the value the window was pinned with (the
        timestamps are around 1.8e9, where one ULP is 2.4e-7).  A pinned
        low that is missed silently would make the replay measure a
        different bounce, so the lookup tolerates that.
        """
        exact = self._window_lows.get(round(window_s, 6))
        if exact is not None:
            return exact
        best: Optional[Tuple[float, float]] = None
        best_delta = 0.001
        for key, value in self._window_lows.items():
            delta = abs(key - window_s)
            if delta <= best_delta:
                best_delta = delta
                best = value
        return best

    def max_since(self, ts: float, until: Optional[float] = None) -> Optional[float]:
        best: Optional[float] = None
        for tick in reversed(self._ticks):
            if until is not None and tick.ts > until:
                continue
            if tick.ts < ts:
                break
            if best is None or tick.price > best:
                best = tick.price
        override = self._override
        if override is not None and override.ts >= ts and (
            until is None or override.ts <= until
        ):
            if best is None or override.price > best:
                best = override.price
        return best

    def min_point_since(self, ts: float, until: Optional[float] = None) -> Optional[Tick]:
        """
        The lowest *point* of the window - the price and its own time.

        The live bot uses this to tell the recorder how low the price went
        between two evaluations, so a replay can rebuild the same window
        bottom even though it did not record every tick.
        """
        best: Optional[Tick] = None
        for tick in reversed(self._ticks):
            if until is not None and tick.ts > until:
                continue
            if tick.ts < ts:
                break
            if best is None or tick.price < best.price:
                best = tick
        return best

    def pct_change_inputs(
        self, window_s: float, now: float
    ) -> Tuple[Optional[float], Optional[float]]:
        """
        The two prices a look-back window is measured from.

        ``current`` is the newest tick at or before ``now`` (the newest
        tick as a fallback), ``past`` the newest tick at or before
        ``now - window_s``.  Both may be None when there is not enough
        history - "no data" is never silently read as "no move".
        """
        current = self.price_at_or_before(now)
        if current is None:
            current = self.last_price()
        past = self.price_at_or_before(now - window_s)
        return current, past

    def pct_change(self, window_s: float, now: float) -> Optional[float]:
        """
        Percent change of the price over the last `window_s` seconds.

        Returns None when there is not enough history to measure the window
        (we must never silently treat "no data" as "0% move").

        When the prices of this window were pinned (``set_window_inputs``)
        the pinned pair is used - it is the pair the live run measured,
        down to the last digit.
        """
        pinned = self._window_inputs.get(round(float(window_s), 6))
        if pinned is not None:
            current, past = pinned
        else:
            current, past = self.pct_change_inputs(window_s, now)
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
