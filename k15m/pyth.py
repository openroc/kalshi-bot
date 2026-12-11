"""
Pyth Network price feed client.

Two transports are supported (both need a free Pyth API key since
2026-07-31; see README "Getting a Pyth API key"):

  transport: "lazer_ws"   (default)
      wss://pyth-lazer-{0,1,2}.dourolabs.app/v1/stream
      Authorization: Bearer <PYTH_API_KEY>
      subscribe: {"type":"subscribe","subscriptionId":1,
                  "priceFeedIds":[<numeric id>],
                  "properties":["price","feedUpdateTimestamp"],
                  "formats":[], "channel":"fixed_rate@200ms"}
      Prices arrive as scaled integers: value = float(price) * 10**exponent

  transport: "hermes_rest"
      GET https://hermes.pyth.network/v2/updates/price/latest?ids[]=<hex>&parsed=true
      Authorization: Bearer <PYTH_API_KEY>
      Response contains parsed[] -> price {price, expo, publish_time}

Feed metadata (numeric Lazer id, Hermes hex id, exponent) is resolved from
the public symbols API: https://pyth.dourolabs.app/v1/symbols
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import aiohttp

from .indicators import PriceSeries

log = logging.getLogger("k15m.pyth")

PriceCallback = Callable[[str, float, float], None]  # (asset, ts, price)

SYMBOLS_URL = "https://pyth.dourolabs.app/v1/symbols"
LAZER_WS_URLS = (
    "wss://pyth-lazer-0.dourolabs.app/v1/stream",
    "wss://pyth-lazer-1.dourolabs.app/v1/stream",
    "wss://pyth-lazer-2.dourolabs.app/v1/stream",
)


class FeedMeta:
    """Everything we need to know about one Pyth feed."""

    def __init__(self, symbol: str, hermes_id: str, lazer_id: Optional[int], exponent: int, min_channel: str) -> None:
        self.symbol = symbol
        self.hermes_id = hermes_id
        self.lazer_id = lazer_id
        self.exponent = exponent
        self.min_channel = min_channel or "fixed_rate@200ms"


def _num(value: Any) -> Optional[float]:
    """Parse a number that may arrive as int, float or numeric string."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


class PythFeed:
    """Maintains the live price series for one asset."""

    def __init__(
        self,
        asset: str,
        pyth_cfg: Dict[str, Any],
        rest_base: str = "https://hermes.pyth.network/v2",
        ws_urls: Tuple[str, ...] = LAZER_WS_URLS,
        stale_after_s: float = 90.0,
        rest_poll_interval_s: float = 3.0,
        transport: str = "lazer_ws",
        api_key: Optional[str] = None,
        on_price: Optional[PriceCallback] = None,
        history_file: Optional[str] = None,
        history_max_rows: int = 200_000,
        history_max_age_s: float = 48 * 3600.0,
    ) -> None:
        self.asset = asset
        self.cfg = pyth_cfg or {}
        self.rest_base = rest_base.rstrip("/")
        self.ws_urls = ws_urls
        self.stale_after_s = stale_after_s
        self.rest_poll_interval_s = rest_poll_interval_s
        self.transport = transport
        self.api_key = api_key or os.getenv("PYTH_API_KEY")
        self.on_price = on_price
        self.history_file = Path(history_file) if history_file else None
        self.history_max_rows = max(1000, int(history_max_rows))
        self.history_max_age_s = float(history_max_age_s)

        self.series = PriceSeries()
        self.meta: Optional[FeedMeta] = None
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
        self._ws_index = 0

    # ---------------------------------------------------------- metadata
    async def resolve_meta(self, session: aiohttp.ClientSession) -> Optional[FeedMeta]:
        """
        Resolve the feed ids and exponent for this asset.

        The symbols API is public, so this works without an API key.
        """
        symbol = str(self.cfg.get("symbol", "")).upper()
        try:
            async with session.get(SYMBOLS_URL, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                entries = await resp.json(content_type=None)
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] could not load Pyth symbols: %s", self.asset, exc)
            entries = []

        best: Optional[FeedMeta] = None
        if isinstance(entries, list):
            configured_id = str(self.cfg.get("price_feed_id") or "")
            query = str(self.cfg.get("query") or "").upper()

            def _meta(entry: Dict[str, Any]) -> FeedMeta:
                return FeedMeta(
                    symbol=str(entry.get("symbol", "")).upper(),
                    hermes_id=str(entry.get("hermes_id") or ""),
                    lazer_id=entry.get("pyth_lazer_id"),
                    exponent=int(entry.get("exponent") or 0),
                    min_channel=str(entry.get("min_channel") or "fixed_rate@200ms"),
                )

            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                entry_symbol = str(entry.get("symbol", "")).upper()
                # 1) exact symbol match
                if symbol and entry_symbol == symbol:
                    best = _meta(entry)
                    break
                # 2) the configured query appears in the symbol
                #    (query "Gold" -> "Metal.Index.GOLD/USD")
                if best is None and query and query in entry_symbol:
                    best = _meta(entry)
                # 3) the configured hex id matches the catalogue
                if best is None and configured_id and entry.get("hermes_id") == configured_id:
                    best = _meta(entry)

        if best is None:
            # Fall back to the id configured by hand.
            hermes_id = str(self.cfg.get("price_feed_id") or "")
            if hermes_id:
                exponent = int(self.cfg.get("exponent", 0) or 0)
                best = FeedMeta(symbol=symbol or hermes_id, hermes_id=hermes_id, lazer_id=None,
                                exponent=exponent, min_channel="fixed_rate@200ms")
                log.warning(
                    "[%s] symbol %s not found in the Pyth symbols API; using the configured id "
                    "(exponent %d, no Lazer id) - check the exponent or the symbol name",
                    self.asset, symbol, exponent,
                )
            else:
                log.error("[%s] could not resolve Pyth feed for %s", self.asset, symbol)
                return None

        # A hand-configured id always wins for the Hermes transport.
        configured = self.cfg.get("price_feed_id")
        if configured and best.hermes_id and configured != best.hermes_id:
            log.info("[%s] using configured feed id %s (catalogue says %s)", self.asset, configured, best.hermes_id)
            best.hermes_id = str(configured)

        self.meta = best
        log.info(
            "[%s] Pyth feed %s (hermes=%s lazer=%s expo=%d)",
            self.asset, best.symbol, best.hermes_id[:12], best.lazer_id, best.exponent,
        )
        return best

    # --------------------------------------------------------- lifecycle
    async def start(self, session: aiohttp.ClientSession) -> None:
        self.started_at = time.time()
        self.load_history()
        if not await self.resolve_meta(session):
            return
        if not self.api_key:
            # Remember *why* there are no prices, so the health message can
            # name the cause instead of saying "no data".
            self.last_error = "no PYTH_API_KEY configured (free key at https://app.pyth.com)"
            log.warning(
                "[%s] %s -- Pyth prices need a free key since 2026-07-31. "
                "The feed will retry in the background.", self.asset, self.last_error
            )
        self._stopping = False
        if self.transport == "hermes_rest":
            self._tasks = [asyncio.create_task(self._rest_loop(session), name=f"pyth-rest-{self.asset}")]
        else:
            self._tasks = [asyncio.create_task(self._ws_loop(session), name=f"pyth-ws-{self.asset}")]

    async def stop(self) -> None:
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

    # ------------------------------------------------------- websocket
    async def _ws_loop(self, session: aiohttp.ClientSession) -> None:
        import websockets

        delay = 3.0
        while not self._stopping:
            if not self.api_key or not self.meta or self.meta.lazer_id is None:
                await asyncio.sleep(delay)
                delay = min(delay * 1.5, 60.0)
                continue
            # Rotate over the Lazer hosts so one broken host cannot block
            # the feed forever.
            url = self.ws_urls[self._ws_index % len(self.ws_urls)]
            self._ws_index = (self._ws_index + 1) % len(self.ws_urls)
            try:
                headers = {"Authorization": f"Bearer {self.api_key}"}
                async with websockets.connect(
                    url, additional_headers=headers, ping_interval=20, ping_timeout=20
                ) as ws:
                    self.connected = True
                    delay = 3.0
                    log.info("[%s] Pyth Lazer websocket connected (%s)", self.asset, url)
                    await self._send_subscribe(ws)
                    async for raw in ws:
                        if self._stopping:
                            break
                        self._handle_ws(raw)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.connected = False
                self.last_error = str(exc)
                log.warning("[%s] Pyth websocket error (%s); retrying in %.0fs", self.asset, exc, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 1.8, 60.0)

    async def _send_subscribe(self, ws) -> None:
        if not self.meta or self.meta.lazer_id is None:
            return
        payload = {
            "type": "subscribe",
            "subscriptionId": 1,
            "priceFeedIds": [self.meta.lazer_id],
            "properties": ["price", "feedUpdateTimestamp"],
            "formats": [],
            "channel": self.meta.min_channel or "fixed_rate@200ms",
            "ignoreInvalidFeeds": True,
        }
        try:
            await ws.send(json.dumps(payload))
        except Exception as exc:  # noqa: BLE001
            log.debug("[%s] subscribe failed: %s", self.asset, exc)

    def _handle_ws(self, raw: Any) -> None:
        try:
            message = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return
        if not isinstance(message, dict):
            return
        kind = message.get("type")
        if kind == "error" or message.get("error"):
            detail = str(message.get("error") or message)
            self.last_error = detail
            log.warning("[%s] Pyth stream error: %s", self.asset, detail)
            return
        if kind == "subscriptionError":
            # The key is valid but the feed is gated (e.g. the metal *index*
            # feeds need the "pyth-indices" entitlement).  Say so, instead
            # of letting the feed look like a plain "no data" problem.
            detail = str(message.get("error") or "subscription rejected")
            self.last_error = detail
            log.warning("[%s] Pyth subscription rejected: %s", self.asset, detail)
            return
        if kind == "subscribedWithInvalidFeedIdsIgnored":
            # Some feeds were dropped.  If OURS was dropped, the health
            # message must name the entitlement problem.
            ignored = message.get("ignoredInvalidFeedIds") or {}
            not_entitled = [str(i) for i in (ignored.get("notEntitled") or [])]
            if self.meta is not None and self.meta.lazer_id is not None:
                if str(self.meta.lazer_id) in not_entitled:
                    self.last_error = (
                        f"feed {self.meta.lazer_id} ({self.meta.symbol}) is not entitled for this "
                        "API key - it needs a Pyth entitlement (see README)"
                    )
                    log.warning("[%s] %s", self.asset, self.last_error)
                    return
            log.info("[%s] subscribed (some feeds ignored: %s)", self.asset, ignored)
            return
        parsed = message.get("parsed")
        if not isinstance(parsed, dict):
            return
        timestamp = parsed.get("timestampUs")
        ts = (float(timestamp) / 1_000_000.0) if timestamp else time.time()
        for feed in parsed.get("priceFeeds", []) or []:
            if not isinstance(feed, dict):
                continue
            # The catalogue stores the Lazer id as an int, the stream may
            # send it as a string -> compare as text, otherwise every price
            # is silently dropped.
            if self.meta and self.meta.lazer_id is not None:
                if str(feed.get("priceFeedId")) != str(self.meta.lazer_id):
                    continue
            value = self._price_value(feed.get("price"))
            if value is None:
                continue
            feed_ts = feed.get("feedUpdateTimestamp")
            if feed_ts:
                ts = float(feed_ts) / 1_000_000.0
            self._apply(value, ts)

    def _price_value(self, raw_price: Any) -> Optional[float]:
        """Lazer sends either a scaled integer string or a {value, exponent} dict."""
        exponent = self.meta.exponent if self.meta else 0
        if isinstance(raw_price, dict):
            value = _num(raw_price.get("value") if raw_price.get("value") is not None else raw_price.get("price"))
            if value is None:
                return None
            exp = raw_price.get("exponent", raw_price.get("expo", exponent))
            return value * (10.0 ** int(exp))
        value = _num(raw_price)
        if value is None:
            return None
        return value * (10.0 ** int(exponent))

    # ------------------------------------------------------------- rest
    async def _rest_loop(self, session: aiohttp.ClientSession) -> None:
        delay = self.rest_poll_interval_s
        while not self._stopping:
            try:
                if not self.api_key or not self.meta:
                    await asyncio.sleep(delay)
                    continue
                query = urlencode({"ids[]": self.meta.hermes_id, "parsed": "true"})
                url = f"{self.rest_base}/updates/price/latest?{query}"
                headers = {"Authorization": f"Bearer {self.api_key}"}
                async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                    payload = await resp.json(content_type=None)
                self.connected = True
                for item in payload.get("parsed", []) or []:
                    price_obj = item.get("price") or {}
                    value = _num(price_obj.get("price"))
                    if value is None:
                        continue
                    expo = int(price_obj.get("expo", item.get("expo", 0)) or 0)
                    ts = float(price_obj.get("publish_time") or time.time())
                    self._apply(value * (10.0 ** expo), ts)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                log.debug("[%s] Pyth REST poll failed: %s", self.asset, exc)
            await asyncio.sleep(delay)

    # ------------------------------------------------------------- misc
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
