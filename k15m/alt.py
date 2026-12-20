"""
Alternative price sources -- the replacement for the Pyth feed.

Why this module exists (2026-12-20)
-----------------------------------
The Pyth feeds the bot used are no longer available without a paid
entitlement:

  * the Hermes REST API answers HTTP 403 "Not entitled" for the metal and
    index feeds (a free key is refused, a valid key without the grant too),
  * the Lazer websocket answers HTTP 429 on every exit that was measured,
  * the public data API (data-api.pyth.network) has been taken down.

The bot still needs one price per 15-minute series.  This module reads
those prices from public alternative markets instead.  It is read-only: it
opens websocket connections to public market feeds and reads public REST
endpoints.  It never sends an order and never touches a trading endpoint.

The unit matters
----------------
Kalshi settles the crypto series on the CF Benchmarks real time index (the
mean of the sixty one-second values of the last minute before the close)
and the metal series on the close of the one-minute Pyth metal index
candle.  The value the exchange settled on is public: the market payload of
a settled contract carries ``expiration_value``.

Measured against that basis (settled BTC contracts, the 60-second
settlement minute of each; see docs/price-source-replacement.md):

    kraken  XBT/USD     +0.36 bps   (scatter 0.93 bps)
    coinbase BTC-USD    +1.19 bps   (scatter 0.71 bps)
    bybit   BTCUSDT     +8.02 bps   (scatter 0.86 bps)
    okx     BTC-USDT    +7.61 bps
    binance BTCUSDT     +7.51 bps

A source quoted in USD sits within about one to two basis points of the
settlement basis; a source quoted in USDT sits about eight basis points
above it - the USDT/USD basis, a constant offset that is small but not
nothing next to the 12-15 bps the setups move.  This module therefore
prefers USD-quoted sources, and the configuration says which source each
asset uses.

The metal series are the open question: the settlement is the close of the
Pyth *metal index* candle, while every free spot source quotes the *spot*
price of the metal.  The two are close but not identical, so the metal
assets carry a measured basis of their own (see the same document).

Interface
---------
The engine expects a price feed to answer four things: a price series, the
age of the last live tick, an error message and the uptime.  ``AltFeed``
provides them, and it reuses the history/staleness machinery of
``PythFeed`` (the price history file, the startup grace, the "a fresh
price clears the error state" rule) so that the two drivers behave the
same way.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import aiohttp

from .pyth import PriceCallback, PythFeed

log = logging.getLogger("k15m.alt")

#: The websocket endpoints of the public market feeds.
KRAKEN_WS_URL = "wss://ws.kraken.com/v2"
COINBASE_WS_URL = "wss://ws-feed.exchange.coinbase.com"

#: The first backoff after a refused connection, and its ceiling.
_BACKOFF_BASE_S = 3.0
_BACKOFF_CAP_S = 300.0
_BACKOFF_JITTER = 0.35

#: How long a websocket may stay silent before it is considered dead.
_WS_IDLE_TIMEOUT_S = 90.0


def _jittered(delay: float, factor: float = _BACKOFF_JITTER) -> float:
    """A wait with a random share added and taken away."""
    base = max(0.0, delay)
    spread = base * factor
    return max(0.5, base + random.uniform(-spread, spread))


def _num(value: Any) -> Optional[float]:
    """Parse a number that may arrive as int, float or numeric string."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def extract_path(payload: Any, path: str) -> Optional[float]:
    """
    Read a number out of a JSON payload by a dotted path.

    ``"price"`` reads the top level, ``"data.0.last"`` walks into a list.
    ``None`` when the path does not exist or does not hold a number.
    """
    node: Any = payload
    for part in (path or "").split("."):
        if not part:
            continue
        if isinstance(node, dict):
            if part not in node:
                return None
            node = node[part]
        elif isinstance(node, list):
            try:
                node = node[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return _num(node)


# ---------------------------------------------------------------------
# Message parsing (pure functions, so they can be tested without a socket)
# ---------------------------------------------------------------------
def parse_kraken_ticker(
    message: Any, symbol_to_asset: Dict[str, str]
) -> List[Tuple[str, float, float]]:
    """
    The prices of one Kraken websocket message.

    ``symbol_to_asset`` maps a Kraken symbol ("BTC/USD") to an asset name
    ("btc").  Returns a list of (asset, price, timestamp).

    The Kraken ticker message carries no timestamp of its own - the time
    belongs to the entry, so the entry's own timestamp is used.  When the
    entry has none, the message is used, and the arrival time last.
    """
    out: List[Tuple[str, float, float]] = []
    if not isinstance(message, dict):
        return out
    if message.get("channel") != "ticker":
        return out
    data = message.get("data")
    if not isinstance(data, list):
        return out
    message_ts = parse_timestamp(message)
    for entry in data:
        if not isinstance(entry, dict):
            continue
        symbol = str(entry.get("symbol") or "")
        asset = symbol_to_asset.get(symbol)
        if not asset:
            continue
        price = _num(entry.get("last"))
        if price is None or price <= 0:
            continue
        out.append((asset, price, parse_timestamp(entry, message_ts)))
    return out


def parse_coinbase_ticker(
    message: Any, product_to_asset: Dict[str, str]
) -> List[Tuple[str, float, float]]:
    """
    The prices of one Coinbase websocket message.

    ``product_to_asset`` maps a product id ("DOGE-USD") to an asset name
    ("doge").  Returns a list of (asset, price, timestamp).

    Both the "ticker" and the "heartbeat" channel carry a price; the
    heartbeat channel refreshes the price of a quiet product roughly every
    five seconds, which is what keeps a thin market from looking dead.
    """
    out: List[Tuple[str, float, float]] = []
    if not isinstance(message, dict):
        return out
    kind = str(message.get("type") or "")
    if kind not in ("ticker", "heartbeat"):
        return out
    product = str(message.get("product_id") or "")
    asset = product_to_asset.get(product)
    if not asset:
        return out
    price = _num(message.get("price"))
    if price is None or price <= 0:
        return out
    out.append((asset, price, parse_timestamp(message)))
    return out


def parse_timestamp(message: Any, default: Optional[float] = None) -> float:
    """The publish time of a websocket message, when it carries one."""
    if isinstance(message, dict):
        for key in ("timestamp", "time"):
            raw = message.get(key)
            if raw is None:
                continue
            if isinstance(raw, (int, float)):
                value = float(raw)
                # Kraken sends milliseconds, Coinbase seconds.
                return value / 1000.0 if value > 1e11 else value
            text = str(raw)
            try:
                from datetime import datetime, timezone

                stamp = datetime.strptime(text.replace("Z", "+0000"), "%Y-%m-%dT%H:%M:%S.%f%z")
                return stamp.replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                try:
                    stamp = datetime.strptime(text.replace("Z", "+0000"), "%Y-%m-%dT%H:%M:%S%z")
                    return stamp.replace(tzinfo=timezone.utc).timestamp()
                except ValueError:
                    continue
    return default if default is not None else time.time()


# ---------------------------------------------------------------------
# The per-asset feed
# ---------------------------------------------------------------------
class AltFeed(PythFeed):
    """
    One asset, fed by an alternative source.

    It reuses the Pyth feed's price series, price history file, freshness
    rules and error handling; only the way the price arrives is different.
    """

    def __init__(
        self,
        asset: str,
        kind: str,
        cfg: Dict[str, Any],
        stale_after_s: float = 90.0,
        on_price: Optional[PriceCallback] = None,
        history_file: Optional[str] = None,
        history_max_rows: int = 200_000,
        history_max_age_s: float = 48 * 3600.0,
        proxy: Optional[str] = None,
        source: Optional["AltSource"] = None,
    ) -> None:
        super().__init__(
            asset=asset,
            pyth_cfg={},
            stale_after_s=stale_after_s,
            on_price=on_price,
            history_file=history_file,
            history_max_rows=history_max_rows,
            history_max_age_s=history_max_age_s,
        )
        self.kind = kind
        self.cfg = dict(cfg or {})
        self.proxy = proxy or None
        self.source = source
        #: The name of the source, for the log and the health report.
        self.source_name = str(self.cfg.get("source") or kind)

    async def start(self, session: aiohttp.ClientSession) -> None:
        """Load the price history and let the source start feeding us."""
        self.started_at = time.time()
        self.load_history()
        self._stopping = False
        if self.source is not None:
            await self.source.start()

    async def stop(self) -> None:
        """Stop the feed and (with it) the source that feeds it."""
        if self.source is not None:
            await self.source.stop()
        await super().stop()

    def apply(self, price: float, ts: Optional[float] = None) -> None:
        """Publish one price of this asset."""
        self._apply(float(price), time.time() if ts is None else float(ts))

    def mark_error(self, message: str) -> None:
        """Remember why the last attempt failed (the health report shows it)."""
        self.last_error = str(message)


# ---------------------------------------------------------------------
# The sources (one connection can serve several assets)
# ---------------------------------------------------------------------
class AltSource:
    """Base class of the connections that feed the assets."""

    def __init__(self, feeds: Dict[str, AltFeed], proxy: Optional[str] = None) -> None:
        self.feeds = dict(feeds)
        self.proxy = proxy or None
        self._task: Optional[asyncio.Task] = None
        self._stopping = False

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping = False
        self._task = asyncio.create_task(self.run(), name=f"alt-{self.kind}")

    async def stop(self) -> None:
        self._stopping = True
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    @property
    def kind(self) -> str:
        return type(self).__name__.lower()

    async def run(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def _mark_all(self, message: str) -> None:
        for feed in self.feeds.values():
            feed.mark_error(message)

    def _clear_all(self) -> None:
        for feed in self.feeds.values():
            feed.connected = True
            feed.last_error = None


class KrakenSource(AltSource):
    """One Kraken websocket that serves several assets."""

    def __init__(
        self,
        feeds: Dict[str, AltFeed],
        symbols: Dict[str, str],
        proxy: Optional[str] = None,
        ws_url: str = KRAKEN_WS_URL,
    ) -> None:
        super().__init__(feeds, proxy)
        #: asset -> Kraken symbol (what is subscribed to)
        self.symbols = dict(symbols)
        #: Kraken symbol -> asset (what the parser looks up)
        self.symbol_to_asset = {symbol: asset for asset, symbol in self.symbols.items()}
        self.ws_url = ws_url

    async def run(self) -> None:
        import websockets

        delay = _BACKOFF_BASE_S
        while not self._stopping:
            try:
                options: Dict[str, Any] = {}
                if self.proxy:
                    options["proxy"] = self.proxy
                async with websockets.connect(
                    self.ws_url, ping_interval=20, ping_timeout=20, open_timeout=30, **options
                ) as ws:
                    delay = _BACKOFF_BASE_S
                    log.info(
                        "kraken websocket connected (%s) for %s",
                        self.ws_url, ", ".join(sorted(self.symbols)),
                    )
                    await ws.send(
                        json.dumps(
                            {
                                "method": "subscribe",
                                "params": {
                                    "channel": "ticker",
                                    "symbol": sorted(self.symbols.values()),
                                    "snapshot": True,
                                },
                            }
                        )
                    )
                    self._clear_all()
                    while not self._stopping:
                        raw = await asyncio.wait_for(ws.recv(), timeout=_WS_IDLE_TIMEOUT_S)
                        self._handle(raw)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._mark_all(str(exc)[:200])
                wait = _jittered(delay)
                log.warning("kraken websocket error (%s); retrying in %.0fs", exc, wait)
                await asyncio.sleep(wait)
                delay = min(delay * 1.8, _BACKOFF_CAP_S)

    def _handle(self, raw: Any) -> None:
        try:
            message = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return
        if isinstance(message, dict) and message.get("success") is False:
            self._mark_failure(message)
            return
        for asset, price, ts in parse_kraken_ticker(message, self.symbol_to_asset):
            feed = self.feeds.get(asset)
            if feed is None:
                continue
            feed.connected = True
            feed.apply(price, ts)

    def _mark_failure(self, message: Dict[str, Any]) -> None:
        """
        A refused subscription only kills the symbol it names.

        Kraken answers one refused symbol with "success": false and names it
        (an unsupported pair, for example).  Marking every feed would hide
        the assets that are in fact being served.
        """
        text = str(message.get("error") or "")
        result = message.get("result")
        symbol = ""
        if isinstance(result, dict):
            symbol = str(result.get("symbol") or result.get("pair") or "")
        asset = self.symbol_to_asset.get(symbol) if symbol else None
        if asset is None:
            self._mark_all(text[:200])
            return
        feed = self.feeds.get(asset)
        if feed is not None:
            feed.mark_error(text[:200])
            feed.connected = False
        log.warning("kraken refused %s (%s): %s", asset, symbol, text)


class CoinbaseSource(AltSource):
    """One Coinbase websocket that serves several assets."""

    def __init__(
        self,
        feeds: Dict[str, AltFeed],
        products: Dict[str, str],
        proxy: Optional[str] = None,
        ws_url: str = COINBASE_WS_URL,
    ) -> None:
        super().__init__(feeds, proxy)
        #: asset -> Coinbase product id (what is subscribed to)
        self.products = dict(products)
        #: Coinbase product id -> asset (what the parser looks up)
        self.product_to_asset = {product: asset for asset, product in self.products.items()}
        self.ws_url = ws_url

    async def run(self) -> None:
        import websockets

        delay = _BACKOFF_BASE_S
        while not self._stopping:
            try:
                options: Dict[str, Any] = {}
                if self.proxy:
                    options["proxy"] = self.proxy
                async with websockets.connect(
                    self.ws_url, ping_interval=20, ping_timeout=20, open_timeout=30, **options
                ) as ws:
                    delay = _BACKOFF_BASE_S
                    log.info(
                        "coinbase websocket connected (%s) for %s",
                        self.ws_url, ", ".join(sorted(self.products)),
                    )
                    await ws.send(
                        json.dumps(
                            {
                                "type": "subscribe",
                                "product_ids": sorted(self.products.values()),
                                "channels": ["ticker", "heartbeat"],
                            }
                        )
                    )
                    self._clear_all()
                    while not self._stopping:
                        raw = await asyncio.wait_for(ws.recv(), timeout=_WS_IDLE_TIMEOUT_S)
                        self._handle(raw)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._mark_all(str(exc)[:200])
                wait = _jittered(delay)
                log.warning("coinbase websocket error (%s); retrying in %.0fs", exc, wait)
                await asyncio.sleep(wait)
                delay = min(delay * 1.8, _BACKOFF_CAP_S)

    def _handle(self, raw: Any) -> None:
        try:
            message = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return
        ts = parse_timestamp(message)
        for asset, price, ts in parse_coinbase_ticker(message, self.product_to_asset):
            feed = self.feeds.get(asset)
            if feed is None:
                continue
            feed.connected = True
            feed.apply(price, ts)


class RestSource(AltSource):
    """One REST endpoint that is polled (used for the metal spot prices)."""

    def __init__(
        self,
        feeds: Dict[str, AltFeed],
        url: str,
        path: str = "price",
        proxy: Optional[str] = None,
        poll_interval_s: float = 2.0,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        super().__init__(feeds, proxy)
        self.url = url
        self.path = path
        self.poll_interval_s = max(0.2, float(poll_interval_s))
        self.headers = dict(headers or {})
        self._session: Optional[aiohttp.ClientSession] = None

    async def run(self) -> None:
        delay = _BACKOFF_BASE_S
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession() as session:
            self._session = session
            while not self._stopping:
                try:
                    payload = await self._fetch(session, timeout)
                    price = extract_path(payload, self.path)
                    if price is None:
                        self._mark_all(f"no price at {self.path!r} in the answer of {self.url}")
                    else:
                        ts = parse_timestamp(payload)
                        for feed in self.feeds.values():
                            feed.connected = True
                            feed.apply(price, ts)
                    delay = _BACKOFF_BASE_S
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self._mark_all(str(exc)[:200])
                    log.warning("rest source error (%s): %s", self.url, exc)
                    delay = min(delay * 1.8, _BACKOFF_CAP_S)
                await asyncio.sleep(self.poll_interval_s if delay <= _BACKOFF_BASE_S else _jittered(delay))

    async def _fetch(self, session: aiohttp.ClientSession, timeout: aiohttp.ClientTimeout) -> Any:
        kwargs: Dict[str, Any] = {"timeout": timeout}
        if self.proxy:
            kwargs["proxy"] = self.proxy
        if self.headers:
            kwargs["headers"] = self.headers
        async with session.get(self.url, **kwargs) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status} from {self.url}")
            return await resp.json(content_type=None)


# ---------------------------------------------------------------------
# Building the feeds from the configuration
# ---------------------------------------------------------------------
def resolve_proxy(cfg: Dict[str, Any]) -> Optional[str]:
    """
    The proxy the alternative sources are read through.

    The configuration wins, then ALT_PROXY, then the proxy the Kalshi calls
    already use (KALSHI_PROXY), then HTTPS_PROXY.  On a mainland-China host
    the public market APIs are unreachable without a proxy.
    """
    for value in (
        str(cfg.get("proxy") or "").strip(),
        os.getenv("ALT_PROXY", ""),
        os.getenv("KALSHI_PROXY", ""),
        os.getenv("HTTPS_PROXY", ""),
    ):
        if value:
            return value
    return None


def build_alt_feeds(
    cfg: Dict[str, Any],
    assets: Sequence[str],
    stale_after_s: float = 90.0,
    on_price: Optional[PriceCallback] = None,
    history_dir: Optional[str] = None,
    history_max_rows: int = 200_000,
    history_max_age_s: float = 48 * 3600.0,
) -> Tuple[Dict[str, AltFeed], List[AltSource]]:
    """
    Build one feed per asset out of the ``price_source.sources`` block.

    Returns the feeds (keyed by asset) and the sources that feed them.
    """
    sources_cfg = cfg.get("sources") or {}
    if not isinstance(sources_cfg, dict):
        sources_cfg = {}
    proxy = resolve_proxy(cfg)
    poll_interval_s = float(cfg.get("poll_interval_s", 2.0) or 2.0)
    # The alternative prices go into their own file: "data/price_<asset>.csv"
    # holds the Pyth history, which is the baseline the settlement checks
    # are made against, so the two must not be mixed.
    history_prefix = str(cfg.get("history_prefix", "alt_") or "alt_")

    feeds: Dict[str, AltFeed] = {}
    sources: List[AltSource] = []
    kraken_feeds: Dict[str, AltFeed] = {}
    kraken_symbols: Dict[str, str] = {}
    coinbase_feeds: Dict[str, AltFeed] = {}
    coinbase_products: Dict[str, str] = {}

    for asset in assets:
        entry = sources_cfg.get(asset) or {}
        if not isinstance(entry, dict):
            entry = {}
        kind = str(entry.get("kind") or "").lower()
        if not kind:
            log.warning("[%s] no alternative price source is configured", asset)
            continue
        history_file = None
        if history_dir:
            history_file = str(Path(history_dir) / f"{history_prefix}{asset}.csv")
        feed = AltFeed(
            asset=asset,
            kind=kind,
            cfg=entry,
            stale_after_s=stale_after_s,
            on_price=on_price,
            history_file=history_file,
            history_max_rows=history_max_rows,
            history_max_age_s=history_max_age_s,
            proxy=proxy,
        )
        feeds[asset] = feed
        if kind == "kraken_ws":
            symbol = str(entry.get("symbol") or "")
            if not symbol:
                log.warning("[%s] kraken_ws needs a symbol", asset)
                continue
            kraken_feeds[asset] = feed
            kraken_symbols[asset] = symbol
        elif kind == "coinbase_ws":
            product = str(entry.get("product") or "")
            if not product:
                log.warning("[%s] coinbase_ws needs a product", asset)
                continue
            coinbase_feeds[asset] = feed
            coinbase_products[asset] = product
        elif kind == "rest_json":
            url = str(entry.get("url") or "")
            if not url:
                log.warning("[%s] rest_json needs a url", asset)
                continue
            source = RestSource(
                {asset: feed},
                url=url,
                path=str(entry.get("path") or "price"),
                proxy=proxy,
                poll_interval_s=float(entry.get("poll_interval_s", poll_interval_s) or poll_interval_s),
            )
            feed.source = source
            sources.append(source)
        else:
            log.warning("[%s] unknown price source kind %r", asset, kind)

    if kraken_feeds:
        source = KrakenSource(kraken_feeds, kraken_symbols, proxy)
        for feed in kraken_feeds.values():
            feed.source = source
        sources.append(source)
    if coinbase_feeds:
        source = CoinbaseSource(coinbase_feeds, coinbase_products, proxy)
        for feed in coinbase_feeds.values():
            feed.source = source
        sources.append(source)

    return feeds, sources


def describe_sources(feeds: Dict[str, AltFeed]) -> List[str]:
    """One line per asset - what it reads and how fresh it is."""
    lines: List[str] = []
    for asset, feed in sorted(feeds.items()):
        age = feed.stale_seconds()
        age_text = "-" if age is None else f"{age:.0f}s"
        error = feed.last_error or ""
        lines.append(
            f"[{asset}] {feed.source_name} ({feed.kind}) age={age_text}"
            + (f" error={error}" if error else "")
        )
    return lines


__all__ = [
    "AltFeed",
    "AltSource",
    "CoinbaseSource",
    "KrakenSource",
    "RestSource",
    "build_alt_feeds",
    "describe_sources",
    "extract_path",
    "parse_coinbase_ticker",
    "parse_kraken_ticker",
    "parse_timestamp",
    "resolve_proxy",
]
