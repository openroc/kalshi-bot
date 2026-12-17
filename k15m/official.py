"""
The official reference sources of the Kalshi 15-minute contracts (P2-2).

Kalshi settles a 15-minute contract against a reference price that the bot
does not read:

* the crypto series settle against the **CF Benchmarks RTI** - the mean of
  the sixty one-second prices of the last minute before the close,
* the metal series settle against a **Pyth metal index**
  (``Metal.Index.1OZGOLD/USD``, ``Metal.Index.SILVER/USD``).

Both sources are served by Kalshi itself, so no second vendor key is
needed - but three things still stand between this bot and them:

1. a Kalshi API key (``KALSHI_API_KEY_ID`` + ``KALSHI_PRIVATE_KEY``): the
   websocket handshake and the REST passthrough are signed requests,
2. an **entitlement** for the CF Benchmarks REST passthrough,
3. a **paid** Pyth data feed ($1,000/month, the first seven days free).

That is why every transport here is **off by default** (``official.enabled:
false`` in config.yaml): with the switch off the client makes no network
call at all and the bot keeps working exactly as before.

What each transport can say
---------------------------

``cf_ws``
    the websocket channel ``cfbenchmarks_value``.  It carries the raw
    index value, the trailing 60-second average and - in the final minute
    before a quarter-hour close - ``last_60s_windowed_average_15min``,
    the average over that minute.  That last field *is* the settlement
    basis of the crypto series, so it is labelled as such; the trailing
    average is not, so it is labelled as an observation.

``cf_rest``
    the REST passthrough ``GET /trade-api/v2/cfbenchmarks/values?id=<id>``.
    It is signed with the same Kalshi key (the query string is *not*
    part of the signature) and costs **50 read tokens** per request - a
    normal request costs 10.  The shape of the CF payload is not
    documented by Kalshi, so the parsing is deliberately tolerant: it
    recognizes the few shapes it knows and returns nothing when it does
    not recognize one.  It never digs a number out of an unknown
    document.

``pyth_ws``
    the websocket channel ``pyth_value``.  A tick of the metal index is
    an **observation**, not the settlement candle close: the feed does
    not say when the exchange takes its candle close, so a tick is
    labelled as an observation and never decides an outcome.

Nothing in this module decides an alert, an outcome or a P/L.  It only
*reads* a reference and writes it into the notes of the journal row, so
that Kalshi's own settlement and the official source can be compared
afterwards (P0-2).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from .kalshi import CF_VALUES_PATH
from .settlement import CONTRACT_WINDOW_S, rule_for_asset

#: How much a clock may differ before a reading is dropped as impossible.
_CLOCK_SKEW_S = 60.0

log = logging.getLogger("k15m.official")

#: The CF Benchmarks index ids of the crypto series the bot follows.
CF_INDEX_IDS: Dict[str, str] = {
    "btc": "BRTI",
    "eth": "ETHUSD_RTI",
    "xrp": "XRPUSD_RTI",
    "sol": "SOLUSD_RTI",
    "doge": "DOGEUSD_RTI",
    "bnb": "BNBUSD_RTI",
    "hype": "HYPEUSD_RTI",
}

#: The Pyth underlyings of the metal series the bot follows.
PYTH_UNDERLYINGS: Dict[str, str] = {
    "gold": "Metal.Index.1OZGOLD/USD",
    "silver": "Metal.Index.SILVER/USD",
}

#: The transports this client knows.
CF_WS = "cf_ws"
CF_REST = "cf_rest"
PYTH_WS = "pyth_ws"
TRANSPORTS = (CF_WS, CF_REST, PYTH_WS)

#: The websocket channels of the two official feeds.
CF_CHANNEL = "cfbenchmarks_value"
PYTH_CHANNEL = "pyth_value"

#: The websocket host of the official feeds (the same one the bot uses).
DEFAULT_WS_URL = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"

#: The kind of a reading that is the settlement basis of the series.
KIND_BASIS = "settlement_basis"

#: The kind of a reading that is only an observation of the source.
KIND_OBSERVATION = "observation"


@dataclass(frozen=True)
class OfficialReading:
    """One reading of an official reference source."""

    asset: str
    source: str                  # human label of the source
    key: str                     # index id / underlying ticker
    value_text: str              # the value exactly as the source wrote it
    value: Optional[float]
    ts: float
    kind: str                    # KIND_BASIS or KIND_OBSERVATION
    window_size: Optional[int] = None
    window_end: Optional[float] = None   # the close the basis belongs to

    def note_text(self) -> str:
        """
        The reading as a short text for the notes column of the journal.

        The journal keeps its 21 columns, so a reference travels as text
        next to the marker that says where the outcome came from.  The
        label is deliberately not "official reference" - that is the word
        the settlement of Kalshi itself uses; this is what the *source*
        said.
        """
        if self.kind == KIND_BASIS:
            label = "official source reference"
        else:
            label = "official source observation"
        ticks = ""
        if self.window_size is not None:
            ticks = f", {self.window_size} ticks"
        return f"{label} {self.value_text} ({self.source}{ticks})"


def _to_float(value: Any) -> Optional[float]:
    """Parse a number that may arrive as int, float or numeric string."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("$", "").replace(",", "")
    if text in ("", "None", "null"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _number_text(value: Any) -> str:
    """
    The number as the source wrote it ("" when it is not a number).

    The value is kept as it is - re-formatting it would only lose digits
    the source may have published on purpose.
    """
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return repr(value) if isinstance(value, float) else str(value)
    text = str(value).strip()
    if text in ("", "None", "null"):
        return ""
    return text


def _avg_block(block: Any) -> Tuple[str, Optional[float], Optional[int]]:
    """
    One ``avg_60s_data`` / ``last_60s_windowed_average_15min`` block.

    Returns (text, value, window_size).  The text is the raw string the
    source published (eight decimals), the value its float, and the
    window size the number of ticks that went into it.
    """
    if not isinstance(block, Mapping):
        return "", None, None
    text = _number_text(block.get("value"))
    value = _to_float(block.get("value"))
    size = block.get("window_size")
    try:
        window_size = int(size) if size is not None else None
    except (TypeError, ValueError):
        window_size = None
    return text, value, window_size


def _window_end(block: Any) -> Optional[float]:
    """
    The close a settlement basis belongs to (unix seconds).

    The CF message carries the end of the window the average was taken
    over - that is the quarter-hour close the basis settles.  A basis
    without it cannot be told apart from the basis of an earlier quarter,
    so it is not used as one.
    """
    if not isinstance(block, Mapping):
        return None
    return _ms(block.get("window_end_ts_exclusive"))


def parse_cf_value(msg: Any) -> Optional[OfficialReading]:
    """
    One ``cfbenchmarks_value`` message (the ``msg`` object of it).

    The channel carries three things: the raw index value, the trailing
    60-second average (``avg_60s_data``) and - only in the final minute
    before a quarter-hour close - ``last_60s_windowed_average_15min``,
    the average over that minute.  The last one is the settlement basis
    of the crypto series (Kalshi settles them against the CF Benchmarks
    RTI), so it wins when it is there; the trailing average is only an
    observation and is labelled as one.
    """
    if not isinstance(msg, Mapping):
        return None
    index_id = str(msg.get("index_id", "") or "").strip()
    if not index_id:
        return None
    basis_text, basis_value, basis_size = _avg_block(
        msg.get("last_60s_windowed_average_15min")
    )
    if basis_text:
        return OfficialReading(
            asset="",
            source=f"CF Benchmarks RTI ({index_id})",
            key=index_id,
            value_text=basis_text,
            value=basis_value,
            ts=_ms(msg.get("received_at")) or time.time(),
            kind=KIND_BASIS,
            window_size=basis_size,
            window_end=_window_end(msg.get("last_60s_windowed_average_15min")),
        )
    text, value, size = _avg_block(msg.get("avg_60s_data"))
    if not text:
        return None
    return OfficialReading(
        asset="",
        source=f"CF Benchmarks ({index_id})",
        key=index_id,
        value_text=text,
        value=value,
        ts=_ms(msg.get("received_at")) or time.time(),
        kind=KIND_OBSERVATION,
        window_size=size,
    )


def parse_pyth_value(msg: Any) -> Optional[OfficialReading]:
    """
    One ``pyth_value`` message (the ``msg`` object of it).

    ``value_usd`` is the price of the underlying in its quoted unit,
    published with eight decimals.  It is an observation: the feed does
    not say when the exchange takes its candle close, so the reading is
    never treated as the settlement price.
    """
    if not isinstance(msg, Mapping):
        return None
    ticker = str(msg.get("underlying_ticker", "") or "").strip()
    if not ticker:
        return None
    text = _number_text(msg.get("value_usd"))
    if not text:
        return None
    return OfficialReading(
        asset="",
        source=f"Pyth {ticker}",
        key=ticker,
        value_text=text,
        value=_to_float(msg.get("value_usd")),
        ts=_ms(msg.get("source_ts_ms")) or _ms(msg.get("received_at")) or time.time(),
        kind=KIND_OBSERVATION,
        window_size=None,
    )


def parse_cf_rest(payload: Any, index_id: str) -> Optional[OfficialReading]:
    """
    The CF Benchmarks REST passthrough payload.

    Kalshi returns the raw CF document under ``data`` but does not
    document its shape, so only a few known shapes are recognized:

    * ``{"data": {"value": ...}}``
    * ``{"data": {"payload": {"value": ...}}}``
    * ``{"data": {"values": [{"value": ...}, ...]}}``
    * the same without the ``data`` wrapper

    The number itself may be called ``value``, ``price`` or ``indexValue``
    - Kalshi does not document the field names either.

    Anything else returns ``None``: an unknown document is not searched
    for a number that looks plausible - a wrong reference is worse than
    no reference.
    """
    if not isinstance(payload, Mapping):
        return None
    data = payload.get("data")
    if not isinstance(data, Mapping):
        data = payload
    for block in _cf_candidates(data):
        text, value = _cf_value_of(block)
        if text:
            return OfficialReading(
                asset="",
                source=f"CF Benchmarks ({index_id})",
                key=index_id,
                value_text=text,
                value=value,
                ts=time.time(),
                kind=KIND_OBSERVATION,
                window_size=None,
            )
    return None


def _cf_candidates(data: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """The blocks of a CF payload that may hold the value."""
    out: List[Mapping[str, Any]] = [data]
    nested = data.get("payload")
    if isinstance(nested, Mapping):
        out.append(nested)
    values = data.get("values")
    if isinstance(values, list):
        for item in values:
            if isinstance(item, Mapping):
                out.append(item)
    return out


def _cf_value_of(block: Mapping[str, Any]) -> Tuple[str, Optional[float]]:
    """The value of one CF block, as it was written ("" when there is none)."""
    for key in ("value", "price", "indexValue"):
        if key in block:
            text = _number_text(block.get(key))
            if text:
                return text, _to_float(block.get(key))
    return "", None


def _ms(value: Any) -> Optional[float]:
    """A unix timestamp in milliseconds as epoch seconds."""
    number = _to_float(value)
    if number is None or number <= 0:
        return None
    return number / 1000.0


class OfficialReferenceClient:
    """
    Reads the official reference sources - off until the config asks for it.

    The client is safe to construct always: with ``official.enabled``
    false it does not open a socket, does not send a request and does
    not even resolve an index id.  Every transport is chosen **per
    asset**, because the crypto series live in the CF Benchmarks feed
    and the metal series in the Pyth feed - one global switch could
    only ever serve one of them.
    """

    def __init__(
        self,
        cfg: Optional[Mapping[str, Any]] = None,
        session: Optional[Any] = None,
        kalshi_client: Optional[Any] = None,
        assets: Optional[List[str]] = None,
        clock=time.time,
    ) -> None:
        self.cfg: Dict[str, Any] = dict(cfg or {})
        self.session = session
        self.kalshi = kalshi_client
        self.clock = clock
        self.enabled = bool(self.cfg.get("enabled", False))
        self.assets = list(assets or [])
        self.rest_cache_s = float(self.cfg.get("rest_cache_s", 900) or 900)
        # How old an observation may be before it says nothing about the
        # price of the contract that is running now.
        self.max_age_s = float(self.cfg.get("max_age_s", CONTRACT_WINDOW_S) or CONTRACT_WINDOW_S)
        self.ws_url = str(
            self.cfg.get("ws_url")
            or getattr(kalshi_client, "ws_url", None)
            or DEFAULT_WS_URL
        )
        self._dropped: Set[str] = set()
        self.transports: Dict[str, str] = self._resolve_transports()
        self.cf_index_ids: Dict[str, str] = dict(CF_INDEX_IDS)
        self.cf_index_ids.update(self._mapping_cfg("cf_index_ids"))
        self.pyth_underlyings: Dict[str, str] = dict(PYTH_UNDERLYINGS)
        self.pyth_underlyings.update(self._mapping_cfg("pyth_underlyings"))
        # The latest reading per asset and the latest settlement basis.
        self._readings: Dict[str, OfficialReading] = {}
        self._basis: Dict[str, OfficialReading] = {}
        self._rest_cache: Dict[str, Tuple[float, OfficialReading]] = {}
        # How many network attempts this client made - the tests use it
        # to prove that a disabled client stays silent.
        self.calls = 0
        self.connected = False
        self.last_error: Optional[str] = None
        self._tasks: List[asyncio.Task] = []
        self._stopping = False
        self._req_id = 0
        self._no_key_warned = False

    # ------------------------------------------------------------ config
    def _mapping_cfg(self, key: str) -> Dict[str, str]:
        raw = self.cfg.get(key)
        if not isinstance(raw, Mapping):
            return {}
        return {str(k).strip().lower(): str(v).strip() for k, v in raw.items() if v}

    def _default_transport(self, asset: str) -> str:
        """
        The transport the settlement rule of the series asks for.

        The crypto series live in the CF Benchmarks feed, the metal series
        in the Pyth feed.  A series the bot does not know gets no feed of
        another series.
        """
        rule = rule_for_asset(asset)
        if rule.key == "cf_benchmarks":
            return CF_WS
        if rule.key in ("pyth_gold", "pyth_silver"):
            return PYTH_WS
        return ""

    def _resolve_transports(self) -> Dict[str, str]:
        """
        The transport of every asset.

        The default follows the settlement rule of the series; the config
        may choose another transport per asset.  A transport name this
        client does not know is dropped - the asset is then left to its
        own rule, never to a transport that does not exist.
        """
        chosen = self._mapping_cfg("transports")
        out: Dict[str, str] = {}
        names = {str(a).strip().lower() for a in self.assets} | set(chosen)
        for name in sorted(names):
            transport = chosen.get(name, "") or self._default_transport(name)
            if transport in TRANSPORTS:
                out[name] = transport
            elif transport:
                self._dropped.add(name)
                log.warning(
                    "unknown official transport %r for %s - known are %s",
                    transport, name, ", ".join(TRANSPORTS),
                )
        return out

    def _active_transports(self) -> Dict[str, str]:
        """The transports of the assets the bot trades (not of a mere override)."""
        wanted = {str(a).strip().lower() for a in self.assets}
        return {a: t for a, t in self.transports.items() if a in wanted}

    def transport_for(self, asset: Any) -> Optional[str]:
        """
        The transport of one asset (None when it has none).

        An asset the configuration named with a transport this client does
        not know has none - a dropped transport is never silently replaced
        by the default of another series.
        """
        name = str(asset or "").strip().lower()
        if name in self._dropped:
            return None
        transport = self.transports.get(name)
        if transport:
            return transport
        return self._default_transport(name) or None

    def index_id_for(self, asset: Any) -> Optional[str]:
        """The CF Benchmarks index id of one asset (None when it has none)."""
        name = str(asset or "").strip().lower()
        if name not in CF_INDEX_IDS and name not in self.pyth_underlyings:
            return None
        return self.cf_index_ids.get(name)

    def underlying_for(self, asset: Any) -> Optional[str]:
        """The Pyth underlying of one asset (None when it has none)."""
        name = str(asset or "").strip().lower()
        return self.pyth_underlyings.get(name)

    # --------------------------------------------------------- lifecycle
    async def start(self) -> None:
        """
        Open the feeds the configuration asks for.

        With the switch off nothing happens at all - no socket, no
        request, no key lookup.
        """
        if not self.enabled:
            log.info(
                "the official reference sources are off (official.enabled=false) - "
                "the bot settles on its own reading"
            )
            return
        if self.session is None and self.kalshi is None:
            log.warning("the official reference sources need a session - they stay off")
            return
        self._stopping = False
        wanted = set(self._active_transports().values())
        if CF_WS in wanted:
            self._tasks.append(asyncio.create_task(self._ws_loop(CF_WS), name="official-cf-ws"))
        if PYTH_WS in wanted:
            self._tasks.append(asyncio.create_task(self._ws_loop(PYTH_WS), name="official-pyth-ws"))
        if CF_REST in wanted:
            log.info(
                "the official reference for the CF series is read over the REST "
                "passthrough (50 read tokens per request, cached for %.0f s)",
                self.rest_cache_s,
            )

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

    # ---------------------------------------------------------- reading
    async def reading_for(self, asset: Any) -> Optional[OfficialReading]:
        """
        The latest reading of one asset (None when there is none).

        For the websocket transports this is the value that came in last;
        for the REST passthrough it is one signed request (cached, because
        every request costs 50 read tokens).
        """
        if not self.enabled:
            return None
        name = str(asset or "").strip().lower()
        transport = self.transport_for(name)
        if transport == CF_REST:
            return await self._fetch_cf_rest(name)
        if transport == CF_WS:
            basis = self._basis.get(name)
            if basis is not None and self._basis_is_current(basis):
                return basis
            reading = self._readings.get(name)
            return reading if self._observation_is_fresh(reading) else None
        if transport == PYTH_WS:
            reading = self._readings.get(name)
            return reading if self._observation_is_fresh(reading) else None
        return None

    def _basis_is_current(self, reading: OfficialReading) -> bool:
        """
        Is this settlement basis still the one of the current quarter?

        The CF channel publishes the average over the last minute before
        every close.  The one of the quarter that is over must not be
        written into the journal as the basis of the next one, so a basis
        is only used while its window belongs to the contract window that
        is running (or to the one that just closed).
        """
        if reading.window_end is None:
            # A basis without a window cannot be placed in time - it is
            # not used as a basis.
            return False
        age = self.clock() - reading.window_end
        return -_CLOCK_SKEW_S <= age <= CONTRACT_WINDOW_S

    def _observation_is_fresh(self, reading: Optional[OfficialReading]) -> bool:
        """An observation older than a contract window says nothing about now."""
        if reading is None:
            return False
        age = self.clock() - reading.ts
        return -_CLOCK_SKEW_S <= age <= self.max_age_s

    async def _fetch_cf_rest(self, asset: str) -> Optional[OfficialReading]:
        """One signed read of the CF Benchmarks REST passthrough."""
        index_id = self.index_id_for(asset)
        if not index_id or self.kalshi is None:
            return None
        now = self.clock()
        cached = self._rest_cache.get(asset)
        if cached is not None and (now - cached[0]) < self.rest_cache_s:
            return cached[1]
        try:
            payload = await self.kalshi.get_cfbenchmarks_value(index_id)
        except Exception as exc:  # noqa: BLE001 - a lookup must never kill the loop
            self.last_error = str(exc)
            log.warning("could not read the CF Benchmarks value of %s: %s", index_id, exc)
            return None
        self.calls += 1
        if not payload:
            self.last_error = "the CF Benchmarks passthrough returned no data"
            log.warning(
                "the CF Benchmarks passthrough returned no data for %s - the "
                "account may have no entitlement for it (or the request was "
                "rate limited)", index_id,
            )
            return None
        reading = parse_cf_rest(payload, index_id)
        if reading is None:
            self.last_error = "the CF Benchmarks payload has an unknown shape"
            log.warning(
                "the CF Benchmarks payload for %s has a shape this client does not "
                "know - no reading is used rather than a guessed number",
                index_id,
            )
            return None
        reading = OfficialReading(
            asset=asset,
            source=reading.source,
            key=reading.key,
            value_text=reading.value_text,
            value=reading.value,
            ts=reading.ts,
            kind=reading.kind,
            window_size=reading.window_size,
        )
        self._readings[asset] = reading
        self._rest_cache[asset] = (now, reading)
        return reading

    # ------------------------------------------------------- websocket
    def _signer(self) -> Optional[Any]:
        signer = getattr(self.kalshi, "signer", None)
        if signer is not None:
            return signer
        try:
            from .kalshi import load_signer_from_env

            return load_signer_from_env()
        except Exception:  # noqa: BLE001
            return None

    def _subscribe_payload(self, transport: str) -> Dict[str, Any]:
        """The subscribe message of a channel."""
        self._req_id += 1
        active = self._active_transports()
        if transport == CF_WS:
            index_ids = sorted(
                {
                    self.index_id_for(asset)
                    for asset, kind in active.items()
                    if kind == CF_WS and self.index_id_for(asset)
                }
            )
            return {
                "id": self._req_id,
                "cmd": "subscribe",
                "params": {"channels": [CF_CHANNEL], "index_ids": index_ids},
            }
        underlyings = sorted(
            {
                self.underlying_for(asset)
                for asset, kind in active.items()
                if kind == PYTH_WS and self.underlying_for(asset)
            }
        )
        return {
            "id": self._req_id,
            "cmd": "subscribe",
            "params": {"channels": [PYTH_CHANNEL], "underlying_tickers": underlyings},
        }

    async def _ws_loop(self, transport: str) -> None:
        import websockets

        proxy = getattr(self.kalshi, "proxy", None)
        delay = 3.0
        while not self._stopping:
            signer = self._signer()
            if signer is None:
                if not self._no_key_warned:
                    self._no_key_warned = True
                    log.warning(
                        "the official reference websocket needs an API key "
                        "(KALSHI_API_KEY_ID + KALSHI_PRIVATE_KEY) - the feed retries "
                        "in the background"
                    )
                await asyncio.sleep(60)
                continue
            headers = signer.headers("GET", "/trade-api/ws/v2")
            try:
                async with websockets.connect(
                    self.ws_url, additional_headers=headers, ping_interval=20,
                    ping_timeout=20, proxy=proxy,
                ) as ws:
                    self.connected = True
                    delay = 3.0
                    log.info("official reference websocket connected (%s, %s)", self.ws_url, transport)
                    payload = self._subscribe_payload(transport)
                    await ws.send(json.dumps(payload))
                    while not self._stopping:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                        except asyncio.TimeoutError:
                            raw = None
                        except websockets.ConnectionClosed:
                            raise
                        if raw is not None:
                            self._handle(raw, transport)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.connected = False
                self.last_error = str(exc)
                log.warning(
                    "the official reference websocket (%s) failed: %s - retrying in %.0fs",
                    transport, exc, delay,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 1.8, 60.0)

    def _handle(self, raw: Any, transport: str) -> None:
        """One websocket message."""
        try:
            message = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return
        if not isinstance(message, dict):
            return
        kind = message.get("type")
        msg = message.get("msg") or {}
        if kind == "error":
            self.last_error = str(msg)
            log.warning("the official reference stream answered with an error: %s", msg)
            return
        if kind == "subscribed":
            log.info("official reference subscribed: %s", msg.get("channel"))
            return
        if kind == CF_CHANNEL:
            reading = parse_cf_value(msg)
            if reading is not None:
                self._store(reading, transport)
            return
        if kind == PYTH_CHANNEL:
            reading = parse_pyth_value(msg)
            if reading is not None:
                self._store(reading, transport)
            return
        if kind in ("cfbenchmarks_value_indexlist", "pyth_value_underlying_list"):
            log.info("official reference index list: %s", msg)
            return

    def _store(self, reading: OfficialReading, transport: str) -> None:
        """Keep a reading under the asset it belongs to."""
        for asset, kind in self._active_transports().items():
            if kind != transport:
                continue
            if transport == CF_WS and self.index_id_for(asset) != reading.key:
                continue
            if transport == PYTH_WS and self.underlying_for(asset) != reading.key:
                continue
            stored = OfficialReading(
                asset=asset,
                source=reading.source,
                key=reading.key,
                value_text=reading.value_text,
                value=reading.value,
                ts=reading.ts,
                kind=reading.kind,
                window_size=reading.window_size,
                window_end=reading.window_end,
            )
            self._readings[asset] = stored
            if stored.kind == KIND_BASIS:
                self._basis[asset] = stored
            return
