"""
Layer 1 - what every price feed has in common.

A *feed* keeps the price series of one asset: it receives prices, keeps
them in a rolling series, writes them to a history file so the series
survives a restart, and knows whether it is still alive.

Two price sources sit on top of this base class:

* :class:`k15m.pyth.PythFeed` - the Pyth Lazer / Hermes stream,
* :class:`k15m.alt.AltFeed`    - the free alternatives (Kraken, Coinbase).

Before this module existed the alternative feed inherited from the Pyth
feed, so the "alternative" source depended on the Pyth source - an
inverted dependency that made the Pyth code the accidental owner of code
both sources shared.  Now the shared part lives here and both sources
inherit from it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .indicators import PriceSeries

log = logging.getLogger("k15m.feed")

#: The callback a feed uses to publish a price: (asset, ts, price).
PriceCallback = Callable[[str, float, float], None]


class BaseFeed:
    """
    Maintains the live price series of one asset.

    This is the part that does not care *where* the price comes from: the
    series, the history file, the freshness rules and the error state.
    A subclass only has to deliver prices (``apply``) and, when it can,
    say that the transport is still alive (``touch``).
    """

    def __init__(
        self,
        asset: str,
        stale_after_s: float = 90.0,
        on_price: Optional[PriceCallback] = None,
        history_file: Optional[str] = None,
        history_max_rows: int = 200_000,
        history_max_age_s: float = 48 * 3600.0,
    ) -> None:
        self.asset = asset
        self.stale_after_s = stale_after_s
        self.on_price = on_price
        self.history_file = Path(history_file) if history_file else None
        self.history_max_rows = max(1000, int(history_max_rows))
        self.history_max_age_s = float(history_max_age_s)

        self.series = PriceSeries()
        self.connected = False
        self.last_message_ts = 0.0
        self.last_error: Optional[str] = None
        # Timestamp of the last *live* tick (history loaded from disk does
        # NOT count - otherwise a restart looks like a dead feed).
        self.last_live_ts = 0.0
        # When the feed was started - used for the startup grace period.
        self.started_at = 0.0
        self._tasks: List[asyncio.Task] = []
        self._stopping = False
        self._history_buffer: List[str] = []
        self._history_rows = 0

    # --------------------------------------------------------- publishing
    def apply(self, price: float, ts: Optional[float] = None) -> None:
        """Publish one price of this asset."""
        self._apply(float(price), time.time() if ts is None else float(ts))

    def _apply(self, price: float, ts: float) -> None:
        self.series.add(ts, price)
        self.last_message_ts = time.time()
        # Only a *live* tick counts towards freshness.  Ticks restored from
        # the history file must not make a restarted feed look healthy.
        self.last_live_ts = max(self.last_live_ts, float(ts))
        # A fresh price clears any earlier transport/entitlement error.
        self.last_error = None
        self._record_history(ts, price)
        if self.on_price:
            self.on_price(self.asset, ts, price)

    def mark_error(self, message: str) -> None:
        """Remember why the last attempt failed (the health report shows it)."""
        self.last_error = str(message)

    # --------------------------------------------------------- lifecycle
    async def _sleep(self, seconds: float) -> None:
        """
        A sleep that a stop can cut short.

        The backoff waits are long (up to five minutes); a shutdown must
        not have to wait for them.
        """
        deadline = time.monotonic() + max(0.0, seconds)
        while not self._stopping:
            left = deadline - time.monotonic()
            if left <= 0:
                return
            await asyncio.sleep(min(left, 0.5))

    async def stop(self) -> None:
        """Stop the feed: cancel its tasks and flush the history file."""
        self._stopping = True
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._tasks = []
        self.connected = False
        self._flush_history()

    # ----------------------------------------------------------- history
    def load_history(self) -> None:
        """
        Load previously recorded ticks so the 1H EMA warms up over restarts.

        The file is trimmed to the configured age/row limits while it is
        read, otherwise it would grow forever (a 200ms feed writes ~400k
        rows per day).
        """
        if not self.history_file or not self.history_file.exists():
            return
        rows: List[Tuple[float, float]] = []
        try:
            with self.history_file.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ts_s, price_s = line.split(",")[:2]
                        rows.append((float(ts_s), float(price_s)))
                    except ValueError:
                        continue
        except OSError as exc:
            log.warning("[%s] could not load price history: %s", self.asset, exc)
            return
        if not rows:
            return

        cutoff = time.time() - self.history_max_age_s
        rows = [row for row in rows if row[0] >= cutoff]
        if len(rows) > self.history_max_rows:
            rows = rows[-self.history_max_rows:]
        for ts, price in rows:
            self.series.add(ts, price)
        self._history_rows = len(rows)
        self._rewrite_history(rows)
        log.info("[%s] loaded %d historical ticks from %s", self.asset, len(rows), self.history_file)

    def _rewrite_history(self, rows: List[Tuple[float, float]]) -> None:
        """Replace the history file with the given rows (atomic)."""
        if not self.history_file:
            return
        tmp = self.history_file.with_suffix(".tmp")
        try:
            self.history_file.parent.mkdir(parents=True, exist_ok=True)
            with tmp.open("w", encoding="utf-8") as fh:
                for ts, price in rows:
                    fh.write(f"{ts:.3f},{price:.8f}\n")
            os.replace(tmp, self.history_file)
            self._history_rows = len(rows)
        except OSError as exc:
            log.warning("[%s] could not rewrite price history: %s", self.asset, exc)
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def _record_history(self, ts: float, price: float) -> None:
        if not self.history_file:
            return
        self._history_buffer.append(f"{ts:.3f},{price:.8f}\n")
        if len(self._history_buffer) >= 200:
            self._flush_history()

    def _flush_history(self) -> None:
        if not self.history_file or not self._history_buffer:
            return
        try:
            self.history_file.parent.mkdir(parents=True, exist_ok=True)
            with self.history_file.open("a", encoding="utf-8") as fh:
                fh.writelines(self._history_buffer)
            self._history_rows += len(self._history_buffer)
        except OSError as exc:
            log.warning("[%s] could not write price history: %s", self.asset, exc)
        finally:
            self._history_buffer.clear()
        # Keep the file bounded: once it is well past the limit, rewrite it
        # with the newest rows only.
        if self._history_rows > self.history_max_rows * 1.5:
            self._trim_history()

    def _trim_history(self) -> None:
        """Rewrite the history file with the newest rows only."""
        if not self.history_file or not self.history_file.exists():
            return
        rows: List[Tuple[float, float]] = []
        try:
            with self.history_file.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ts_s, price_s = line.split(",")[:2]
                        rows.append((float(ts_s), float(price_s)))
                    except ValueError:
                        continue
        except OSError:
            return
        cutoff = time.time() - self.history_max_age_s
        rows = [row for row in rows if row[0] >= cutoff]
        if len(rows) > self.history_max_rows:
            rows = rows[-self.history_max_rows:]
        self._rewrite_history(rows)

    # ------------------------------------------------------------ status
    def stale_seconds(self, now: Optional[float] = None) -> Optional[float]:
        """
        Age of the last LIVE price tick.

        Returns None when no live tick has arrived yet.  Ticks that were
        restored from the history file are ignored on purpose: after a
        restart the old file would otherwise look like a feed that has
        been dead for minutes.
        """
        if not self.last_live_ts:
            return None
        current = now if now is not None else time.time()
        return max(0.0, current - self.last_live_ts)

    def uptime_seconds(self, now: Optional[float] = None) -> float:
        """Seconds since the feed was started (0 when it was never started)."""
        if not self.started_at:
            return 0.0
        current = now if now is not None else time.time()
        return max(0.0, current - self.started_at)

    def is_stale(self, now: Optional[float] = None) -> bool:
        stale = self.stale_seconds(now)
        return stale is None or stale > self.stale_after_s
