"""
Kalshi market-data client (READ ONLY).

READ ONLY BY CONSTRUCTION
--------------------------
* Every REST call goes through `_assert_read_only()`, which raises if the
  path looks like an order/trade/portfolio endpoint.
* The websocket subscribes to the public `ticker` and `orderbook_delta`
  channels only.  There is no order channel on this client.

API notes (current 2026 contract):
* REST base: https://external-api.kalshi.com/trade-api/v2
  (the legacy api.elections.kalshi.com host still works)
* WebSocket: wss://external-api-ws.kalshi.com/trade-api/ws/v2
* The websocket handshake requires API key headers (even for public
  channels): KALSHI-ACCESS-KEY / -SIGNATURE / -TIMESTAMP, where the
  signature covers "{timestamp_ms}GET/trade-api/ws/v2".
* REST public market data works without a key; a key is only needed for the
  websocket (and never for trading here).
* Order books are published as BIDS on both sides, so
  yes_ask = 1 - best_no_bid and no_ask = 1 - best_yes_bid.
* Prices may be quoted in dollars (0.5600) or in cents (56); everything is
  normalised to integer cents inside this module.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Set

# MUST come before "import aiohttp": aiohttp freezes its SSL context at
# import time, and that context only picks up SSL_CERT_FILE if the variable
# is already exported.  See k15m/bootstrap.py for the details.
from .bootstrap import ensure_ssl_env  # noqa: E402

ensure_ssl_env()

import aiohttp  # noqa: E402

log = logging.getLogger("k15m.kalshi")

FORBIDDEN_PATH_FRAGMENTS = ("order", "portfolio", "cancel", "fcm", "create_batch")

#: The read-only endpoints that the guard lets through although their path
#: holds a forbidden word.  ``GET /markets/{ticker}/orderbook`` is market
#: *data* - the depth of the book - and not a trading endpoint; without it the
#: size behind a price is unknown and no fill can be checked (P0-1).  Every
#: other path that holds "order" (the orders, the batch order, the portfolio)
#: is still refused.
READ_ONLY_ALLOWED_PATHS = (
    re.compile(r"^/markets/[^/]+/orderbook$"),
)

#: The path of the CF Benchmarks REST passthrough (the official index
#: values of the crypto series, served by Kalshi itself).  The signature
#: covers this path *without* the query string.
CF_VALUES_PATH = "/cfbenchmarks/values"


class ReadOnlyViolation(RuntimeError):
    """Raised if something ever tries to hit a non read-only Kalshi endpoint."""


PROXY_SCHEMES = ("http://", "https://", "socks5://", "socks5h://", "socks4://")


def normalize_proxy(raw: Optional[str]) -> Optional[str]:
    """
    Clean up a proxy URL and check that it is usable.

    * "sock5://" is a common typo for "socks5://" - fix it.
    * aiohttp only speaks HTTP CONNECT, so the proxy has to accept that
      (Clash / v2ray "mixed" ports and sing-box do).
    * the websocket client needs python-socks for a socks:// proxy; an
      http:// proxy works out of the box.
    """
    value = (raw or "").strip()
    if not value:
        return None
    if value.lower().startswith("sock5://"):
        value = "socks5://" + value[len("sock5://"):]
    scheme = value.split("://", 1)[0].lower()
    if scheme not in [s.split("://")[0] for s in PROXY_SCHEMES]:
        log.warning("Unknown proxy scheme %r - expected one of %s", scheme, ", ".join(PROXY_SCHEMES))
    return value


def describe_transport_error(exc: BaseException) -> str:
    """
    Turn a transport error into something a human can act on.

    "TimeoutError()" tells the user nothing.  The most common cause is a
    network that cannot reach Kalshi at all (e.g. a mainland-China
    connection), so say that - and say what to do about it.
    """
    raw = str(exc) or repr(exc)
    text = raw.lower()
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timeout" in text:
        return (
            "connection timed out - this host cannot reach Kalshi "
            "(blocked network? run the bot on a VPS outside mainland China "
            "or set kalshi.proxy)"
        )
    # Check the TLS failure first: aiohttp wraps it in a ClientConnector
    # error, so the generic "cannot connect" wording below would blame the
    # network for a broken CA bundle.
    if "certificate" in text or "sslcertverification" in text:
        return (
            "TLS certificate verification failed - the CA bundle could not be "
            "verified (set SSL_CERT_FILE to a valid CA bundle, e.g. "
            "/etc/ssl/cert.pem on macOS)"
        )
    if "cannot connect" in text or "refused" in text or "connectorerror" in text:
        return (
            "connection refused - this host cannot reach Kalshi "
            "(blocked network? run the bot on a VPS outside mainland China "
            "or set kalshi.proxy)"
        )
    if "name or service not known" in text or "getaddrinfo" in text:
        return "DNS lookup failed for the Kalshi host (blocked DNS? try a VPS or set kalshi.proxy)"
    return raw


#: How often a rate limited read is retried before the request is given up
#: on.  Both machines share one quota per exit IP, so a 429 is ordinary
#: traffic on a busy afternoon, not a broken installation.
RATE_LIMIT_MAX_RETRIES = 3
#: The first backoff.  Every further attempt doubles it.
RATE_LIMIT_BASE_DELAY_S = 1.0
#: The ceiling of a single backoff - the server may ask for more, but a
#: read that waits a minute is worse than a read that gives up.
RATE_LIMIT_MAX_DELAY_S = 20.0
#: The ceiling of the total time one request may spend waiting.  A caller
#: of ``_get`` must not be blocked for minutes.
RATE_LIMIT_TOTAL_BUDGET_S = 45.0


def parse_retry_after(value: Optional[str]) -> Optional[float]:
    """
    Read the ``Retry-After`` header of a 429 answer.

    The header holds either a number of seconds ("5") or an HTTP date
    ("Wed, 21 Oct 2015 07:28:00 GMT").  Both are read; anything else is
    ignored (``None``), and the caller falls back to its own backoff.
    """
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        pass
    else:
        return max(0.0, seconds)
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, when.timestamp() - time.time())


def _assert_read_only(path: str) -> None:
    lowered = path.lower()
    for pattern in READ_ONLY_ALLOWED_PATHS:
        if pattern.match(lowered):
            return
    for fragment in FORBIDDEN_PATH_FRAGMENTS:
        if fragment in lowered:
            raise ReadOnlyViolation(f"refusing to call non read-only Kalshi endpoint: {path!r}")


def to_cents(value: Any) -> Optional[int]:
    """
    Normalise a Kalshi price to integer cents.

    Kalshi quotes dollars ("0.5600") on newer endpoints and cents (56) on
    some others.  Anything strictly below 1 is treated as a dollar quote.
    """
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip().replace("$", "")
        if value in ("", "None", "null"):
            return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return 0
    if number < 1.0:
        return int(round(number * 100))
    return int(round(number))


def _quote_cents(value: Any) -> Optional[int]:
    """
    A price quote, in cents, or None when there is no quote.

    The new Kalshi payloads quote every price as a dollars string
    ("0.8700").  A quote of exactly 0 means "no market here", not "free",
    so it is reported as missing - otherwise a missing quote would look
    like a 0c ask and fire bogus alerts.
    """
    cents = to_cents(value)
    if cents is None or cents <= 0:
        return None
    return cents


def _dollars_cents(value: Any) -> Optional[int]:
    """
    A price out of a ``*_dollars`` field, in cents.

    Those fields are always dollars, never cents: "1.0000" is $1.00 = 100c.
    The heuristic of `to_cents` cannot be used here - it reads every value
    from 1 upwards as cents, so a certain market ("1.0000") would turn into
    a 1c quote and a claim could miss its take profit.
    A quote of 0 means "no market here" and is reported as missing.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().replace("$", "")
        if value in ("", "None", "null"):
            return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    cents = int(round(number * 100))
    if cents <= 0:
        return None
    return cents


def _price_cents(market: Dict[str, Any], *names: str) -> Optional[int]:
    """
    Read the first usable price from a set of candidate field names.

    A ``*_dollars`` field is a dollar price and is always read as one; the
    plain fields of the older payloads are cent prices.
    """
    for name in names:
        if name not in market:
            continue
        raw = market.get(name)
        cents = _dollars_cents(raw) if name.endswith("_dollars") else _quote_cents(raw)
        if cents is not None:
            return cents
    return None


def _to_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _parse_ts(value: Any) -> float:
    """
    Parse a Kalshi timestamp.

    The API now returns ISO-8601 strings ("2026-12-11T09:45:00Z"), older
    payloads used epoch seconds.  Both have to work, and a missing or
    broken value must never raise - it would kill the discovery loop.
    """
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    iso = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        parsed = None
    if parsed is not None:
        if parsed.tzinfo is None:
            # A timestamp without an offset is UTC (that is how Kalshi
            # writes them); never let the local timezone shift it.
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(text, fmt)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except ValueError:
            continue
    log.warning("could not parse Kalshi timestamp %r", text)
    return 0.0


@dataclass
class Contract:
    """A single 15-minute Kalshi contract."""

    ticker: str
    event_ticker: str = ""
    series_ticker: str = ""
    title: str = ""
    target_price: Optional[float] = None
    open_time: float = 0.0
    close_time: float = 0.0
    yes_bid: Optional[int] = None
    yes_ask: Optional[int] = None
    no_bid: Optional[int] = None
    no_ask: Optional[int] = None
    last_price: Optional[int] = None
    volume: int = 0
    status: str = ""
    rules: str = ""
    strike_minute: int = 0
    updated_ts: float = 0.0
    # The official settlement of the contract (P2-1): the price Kalshi
    # settled it against ("expiration_value"), the moment it settled
    # ("settlement_ts", a few seconds after the close) and the result.
    # They are empty while the market is still open.
    expiration_value: Optional[float] = None
    settlement_ts: float = 0.0
    result: str = ""

    def minutes_left(self, now: Optional[float] = None) -> Optional[float]:
        now = now if now is not None else time.time()
        if not self.close_time:
            return None
        return max(0.0, (self.close_time - now) / 60.0)

    def is_live(self, now: Optional[float] = None) -> bool:
        now = now if now is not None else time.time()
        return bool(self.open_time) and self.open_time <= now < self.close_time

    def ask_for(self, side: str) -> Optional[int]:
        """Best ask in cents for buying YES / NO."""
        if side.upper() == "YES":
            return self.yes_ask
        if self.no_ask is not None:
            return self.no_ask
        if self.yes_bid is not None:
            return max(0, 100 - self.yes_bid)
        return None

    def mid_for(self, side: str) -> Optional[int]:
        if side.upper() == "YES":
            if self.yes_bid is not None and self.yes_ask is not None:
                return (self.yes_bid + self.yes_ask) // 2
            return self.yes_bid if self.yes_bid is not None else self.last_price
        if self.no_bid is not None and self.no_ask is not None:
            return (self.no_bid + self.no_ask) // 2
        return self.no_bid if self.no_bid is not None else self.last_price


_TARGET_RE = re.compile(r"(?:at least|above|over|target price[:\s]*)\s*\$?([0-9][0-9,]*(?:\.[0-9]+)?)", re.I)


def parse_target_price(market: Dict[str, Any]) -> Optional[float]:
    """Extract the strike ("Target Price") from a market payload."""
    # The new payloads carry the strike as a number (floor_strike/cap_strike)
    # and repeat it in the subtitle ("Target Price: $3,725.50").
    for key in ("target_price", "strike_price", "floor_strike", "cap_strike"):
        value = market.get(key)
        if value is None or isinstance(value, bool):
            continue
        number = _to_float(value)
        if number and number > 0:
            return number
    for key in ("yes_sub_title", "no_sub_title"):
        value = market.get(key)
        if isinstance(value, str):
            match = _TARGET_RE.search(value)
            if match:
                parsed = _to_float(match.group(1))
                if parsed and parsed > 0:
                    return parsed
    rules = market.get("rules_primary") or market.get("rules") or ""
    if isinstance(rules, str):
        match = _TARGET_RE.search(rules)
        if match:
            parsed = _to_float(match.group(1))
            if parsed and parsed > 0:
                return parsed
    return None


def parse_contract(market: Dict[str, Any], series_ticker: Optional[str] = None) -> Contract:
    """
    Turn a raw Kalshi market dict into a Contract.

    The 2026 API returns ISO-8601 timestamps, dollar prices in
    "*_dollars" fields and float volumes in "*_fp" fields; the older
    payloads used epoch seconds, integer cent prices and plain "volume".
    Both shapes are accepted here.

    `series_ticker` is injected by the caller: the market payload itself
    no longer carries it (only the /events payload does).
    """
    ticker = str(market.get("ticker") or "")
    strike_minute = 0
    if "-" in ticker:
        tail = ticker.rsplit("-", 1)[-1]
        if tail.isdigit():
            strike_minute = int(tail)
    volume = _to_float(market.get("volume_fp"))
    if volume is None:
        volume = _to_float(market.get("volume"))
    return Contract(
        ticker=ticker,
        event_ticker=str(market.get("event_ticker") or ""),
        series_ticker=str(market.get("series_ticker") or series_ticker or ""),
        title=str(market.get("title") or ""),
        target_price=parse_target_price(market),
        open_time=_parse_ts(market.get("open_time")),
        close_time=_parse_ts(market.get("close_time")),
        yes_bid=_price_cents(market, "yes_bid_dollars", "yes_bid"),
        yes_ask=_price_cents(market, "yes_ask_dollars", "yes_ask"),
        no_bid=_price_cents(market, "no_bid_dollars", "no_bid"),
        no_ask=_price_cents(market, "no_ask_dollars", "no_ask"),
        last_price=_price_cents(market, "last_price_dollars", "last_price", "price"),
        volume=int(volume) if volume is not None else 0,
        status=str(market.get("status") or ""),
        rules=str(market.get("rules_primary") or market.get("rules") or ""),
        strike_minute=strike_minute,
        updated_ts=time.time(),
        expiration_value=_to_float(market.get("expiration_value")),
        settlement_ts=_parse_ts(market.get("settlement_ts")),
        result=str(market.get("result") or ""),
    )


# ------------------------------------------------------------------ auth
class KalshiSigner:
    """
    Signs Kalshi requests.

    Supports RSA (RSA-PSS / SHA-256) and Ed25519 private keys, which is
    what Kalshi issues today (Ed25519 is the default for new keys).
    """

    def __init__(self, key_id: str, pem: str) -> None:
        from cryptography.hazmat.primitives import serialization

        self.key_id = key_id
        pem_bytes = pem.encode("utf-8") if isinstance(pem, str) else pem
        self.key = serialization.load_pem_private_key(pem_bytes, password=None)

    def sign(self, message: str) -> str:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

        raw = message.encode("utf-8")
        if isinstance(self.key, ed25519.Ed25519PrivateKey):
            signature = self.key.sign(raw)
        else:
            signature = self.key.sign(
                raw,
                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                hashes.SHA256(),
            )
        return base64.b64encode(signature).decode("utf-8")

    def headers(self, method: str, path: str) -> Dict[str, str]:
        timestamp = str(int(time.time() * 1000))
        signature = self.sign(f"{timestamp}{method.upper()}{path}")
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-SIGNATURE": signature,
            "KALSHI-ACCESS-TIMESTAMP": timestamp,
        }


def load_signer_from_env() -> Optional[KalshiSigner]:
    """Build a signer from KALSHI_API_KEY_ID / KALSHI_PRIVATE_KEY if present."""
    key_id = os.getenv("KALSHI_API_KEY_ID")
    pem = os.getenv("KALSHI_PRIVATE_KEY")
    if not key_id or not pem:
        return None
    try:
        return KalshiSigner(key_id.strip(), pem.replace("\\n", "\n"))
    except Exception as exc:  # noqa: BLE001
        log.error("could not load Kalshi private key: %s", exc)
        return None


# --------------------------------------------------------------- client
class KalshiClient:
    """Async HTTP client for Kalshi's public market data."""

    def __init__(self, cfg: Dict[str, Any], session: aiohttp.ClientSession) -> None:
        self.cfg = cfg or {}
        self.session = session
        self.base_url = str(self.cfg.get("base_url", "https://external-api.kalshi.com/trade-api/v2")).rstrip("/")
        # Optional proxy for networks that cannot reach Kalshi directly
        # (config `kalshi.proxy`, or the KALSHI_PROXY / HTTPS_PROXY env).
        self.proxy = normalize_proxy(
            self.cfg.get("proxy") or os.getenv("KALSHI_PROXY") or os.getenv("HTTPS_PROXY")
        )
        self.signer = load_signer_from_env()
        self.bearer = os.getenv("KALSHI_BEARER_TOKEN") or None
        self._req_id = 0
        # Last transport error, so the health check can tell the user *why*
        # there is no market data instead of staying silent.
        self.last_error: Optional[str] = None
        self._last_error_log = 0.0

    # --------------------------------------------------------------- get
    def _headers(self, path: str) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if self.bearer:
            headers["Authorization"] = f"Bearer {self.bearer}"
        elif self.signer:
            # The signed path must include the /trade-api/v2 prefix.
            api_path = "/trade-api/v2" + path
            headers.update(self.signer.headers("GET", api_path))
        return headers

    def _backoff_delay(
        self,
        retry_after: Optional[str],
        attempt: int,
        waited: float,
    ) -> Optional[float]:
        """
        How long to wait before the next attempt after a 429.

        ``None`` means "do not try again": either the retries are used up or
        the total waiting budget of this request is spent.  The delay never
        exceeds the ceiling of a single backoff and never pushes the total
        waiting time of the request past its budget.
        """
        if attempt >= RATE_LIMIT_MAX_RETRIES:
            return None
        budget = RATE_LIMIT_TOTAL_BUDGET_S - waited
        if budget <= 0.0:
            return None
        asked = parse_retry_after(retry_after)
        if asked is None:
            asked = RATE_LIMIT_BASE_DELAY_S * (2 ** attempt)
        delay = min(asked, RATE_LIMIT_MAX_DELAY_S, budget)
        if delay <= 0.0:
            return None
        return delay

    async def _get(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 20.0,
    ) -> Dict[str, Any]:
        """
        A read-only GET with a bounded backoff for the rate limiter.

        A 429 is not an error here: the quota is shared per exit IP and both
        machines read the same markets.  The answer is honoured
        (``Retry-After``, in seconds or as an HTTP date), the wait grows
        exponentially when the server says nothing, and the total waiting
        time of one request stays bounded - so a busy afternoon slows the
        reads down but never blocks the alert loop for minutes.
        """
        _assert_read_only(path)
        url = f"{self.base_url}{path}"
        attempt = 0
        waited = 0.0
        while True:
            try:
                async with self.session.get(
                    url, params=params, headers=self._headers(path),
                    timeout=aiohttp.ClientTimeout(total=timeout), proxy=self.proxy,
                ) as resp:
                    if resp.status == 404:
                        return {}
                    if resp.status == 429:
                        delay = self._backoff_delay(
                            resp.headers.get("Retry-After"), attempt, waited
                        )
                        if delay is None:
                            log.warning(
                                "Kalshi rate limited (429) on %s - giving up after "
                                "%d attempt(s), %.1fs of waiting",
                                path, attempt, waited,
                            )
                            return {}
                        log.warning(
                            "Kalshi rate limited (429) on %s - retrying in %.1fs "
                            "(attempt %d of %d)",
                            path, delay, attempt + 1, RATE_LIMIT_MAX_RETRIES,
                        )
                        await asyncio.sleep(delay)
                        waited += delay
                        attempt += 1
                        continue
                    payload = await resp.json(content_type=None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                # Some aiohttp errors carry an empty message - keep the type.
                detail = describe_transport_error(exc)
                self.last_error = detail
                # A dead network is worth a warning - but only once a minute,
                # otherwise the log is flooded with the same line.
                now = time.time()
                if (now - self._last_error_log) > 60:
                    self._last_error_log = now
                    log.warning("Kalshi GET %s failed: %s", path, detail)
                else:
                    log.debug("Kalshi GET %s failed: %s", path, detail)
                return {}
            self.last_error = None
            return payload if isinstance(payload, dict) else {}

    # --------------------------------------------------------- preflight
    async def preflight(self, timeout_s: float = 8.0) -> Optional[str]:
        """
        Check once that the Kalshi API is reachable.

        Returns None when it is, otherwise a human readable reason
        ("connection timed out - this host cannot reach Kalshi ...").
        Only a read endpoint is touched.
        """
        _assert_read_only("/markets")
        url = f"{self.base_url}/markets"
        params = {"series_ticker": "KXGOLD15M", "status": "open", "limit": 1}
        try:
            async with self.session.get(
                url, params=params, timeout=aiohttp.ClientTimeout(total=timeout_s), proxy=self.proxy
            ) as resp:
                await resp.text()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            reason = describe_transport_error(exc)
            self.last_error = reason
            return reason
        return None

    async def get_markets(
        self, series_ticker: str, status: Optional[str] = "open", limit: int = 100
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"series_ticker": series_ticker, "limit": limit}
        if status:
            params["status"] = status
        payload = await self._get("/markets", params)
        markets = payload.get("markets") or []
        return [m for m in markets if isinstance(m, dict)]

    async def get_market(self, ticker: str) -> Dict[str, Any]:
        payload = await self._get(f"/markets/{ticker}")
        return payload.get("market") or {}

    async def get_orderbook(self, ticker: str, timeout: float = 5.0) -> Dict[str, Any]:
        """
        The order book of one market (read only).

        This is the depth of the book - the size behind every price - and it
        is the only way to tell afterwards whether a fill at a price was
        possible (P0-1).  It is the one read-only endpoint whose path holds
        the word "order"; every trading endpoint is still refused.

        An empty answer means "nothing to say": a 404, a 429 or a body that
        is not a book.  The caller treats that as a missing measurement.
        """
        return await self._get(f"/markets/{ticker}/orderbook", timeout=timeout)

    async def get_cfbenchmarks_value(self, index_id: str) -> Dict[str, Any]:
        """
        One CF Benchmarks index value through the REST passthrough.

        ``GET /trade-api/v2/cfbenchmarks/values?id=<index id>`` is signed
        with the same Kalshi key as every other read - no second vendor
        key - but it is only available to accounts with the CF
        entitlement, and every request costs 50 read tokens instead of
        10.  The signature covers the path without the query string, so
        the query travels as a parameter.

        An empty answer means "nothing to say": a 404 (no entitlement or
        no such index), a 429 or a body that is not a document.
        """
        return await self._get(CF_VALUES_PATH, {"id": index_id})

    async def get_events(self, series_ticker: str, status: str = "open", limit: int = 50) -> List[Dict[str, Any]]:
        payload = await self._get("/events", {"series_ticker": series_ticker, "status": status, "limit": limit})
        events = payload.get("events") or []
        return [e for e in events if isinstance(e, dict)]


# --------------------------------------------------------------- book
class OrderBook:
    """Local mirror of one market's order book (bids only, on both sides)."""

    def __init__(self) -> None:
        self.yes: Dict[float, float] = {}
        self.no: Dict[float, float] = {}
        self.seq: Optional[int] = None
        self.updated_ts: float = 0.0

    def apply_snapshot(self, book: Dict[str, Any]) -> None:
        self.yes = self._levels(book.get("yes"))
        self.no = self._levels(book.get("no"))

    @staticmethod
    def _levels(raw: Any) -> Dict[float, float]:
        out: Dict[float, float] = {}
        if not isinstance(raw, list):
            return out
        for level in raw:
            if isinstance(level, (list, tuple)) and len(level) >= 2:
                price = _to_float(level[0])
                size = _to_float(level[1])
                if price is None or size is None:
                    continue
                if size <= 0:
                    continue
                out[price] = size
        return out

    def apply_delta(self, price: Any, side: Any, count: Any) -> None:
        p = _to_float(price)
        c = _to_float(count)
        if p is None or c is None:
            return
        book = self.yes if str(side).lower() == "yes" else self.no
        if c <= 0:
            book.pop(p, None)
        else:
            book[p] = c

    def best_bid(self, side: str) -> Optional[float]:
        book = self.yes if side == "yes" else self.no
        return max(book) if book else None

    def yes_bid(self) -> Optional[int]:
        value = self.best_bid("yes")
        return None if value is None else to_cents(value)

    def no_bid(self) -> Optional[int]:
        value = self.best_bid("no")
        return None if value is None else to_cents(value)

    def yes_ask(self) -> Optional[int]:
        no_bid = self.no_bid()
        return None if no_bid is None else max(0, 100 - no_bid)

    def no_ask(self) -> Optional[int]:
        yes_bid = self.yes_bid()
        return None if yes_bid is None else max(0, 100 - yes_bid)


class MarketBook:
    """Latest known state of the contracts we are watching."""

    def __init__(self) -> None:
        self.contracts: Dict[str, Contract] = {}
        self.books: Dict[str, OrderBook] = {}

    def get(self, ticker: str) -> Optional[Contract]:
        return self.contracts.get(ticker)

    def put(self, contract: Contract) -> None:
        self.contracts[contract.ticker] = contract

    def book(self, ticker: str) -> OrderBook:
        if ticker not in self.books:
            self.books[ticker] = OrderBook()
        return self.books[ticker]

    # -------------------------------------------------------- ws updates
    def apply_ticker(self, msg: Dict[str, Any]) -> None:
        ticker = msg.get("market_ticker")
        if not ticker:
            return
        contract = self.contracts.get(ticker)
        if contract is None:
            return
        yes_bid = _price_cents(msg, "yes_bid_dollars", "yes_bid")
        yes_ask = _price_cents(msg, "yes_ask_dollars", "yes_ask")
        no_bid = _price_cents(msg, "no_bid_dollars", "no_bid")
        no_ask = _price_cents(msg, "no_ask_dollars", "no_ask")
        last = _price_cents(msg, "last_price_dollars", "last_price", "price")
        if yes_bid is not None:
            contract.yes_bid = yes_bid
        if yes_ask is not None:
            contract.yes_ask = yes_ask
        if no_bid is not None:
            contract.no_bid = no_bid
        if no_ask is not None:
            contract.no_ask = no_ask
        if last is not None:
            contract.last_price = last
        for volume_key in ("volume_fp", "volume"):
            if msg.get(volume_key) is not None:
                volume = _to_float(msg.get(volume_key))
                if volume is not None:
                    contract.volume = int(volume)
                    break
        contract.updated_ts = time.time()

    def apply_orderbook_snapshot(self, msg: Dict[str, Any], seq: Optional[int]) -> None:
        ticker = msg.get("market_ticker")
        if not ticker:
            return
        book = self.book(ticker)
        book.apply_snapshot(msg.get("orderbook") or {})
        book.seq = seq
        book.updated_ts = time.time()
        contract = self.contracts.get(ticker)
        if contract is not None:
            contract.yes_bid = book.yes_bid() or contract.yes_bid
            contract.yes_ask = book.yes_ask() or contract.yes_ask
            contract.no_bid = book.no_bid() or contract.no_bid
            contract.no_ask = book.no_ask() or contract.no_ask
            contract.updated_ts = time.time()

    def apply_orderbook_delta(self, msg: Dict[str, Any], seq: Optional[int]) -> None:
        ticker = msg.get("market_ticker")
        if not ticker:
            return
        book = self.book(ticker)
        book.apply_delta(msg.get("price"), msg.get("side"), msg.get("count"))
        book.seq = seq
        book.updated_ts = time.time()
        contract = self.contracts.get(ticker)
        if contract is not None:
            contract.yes_bid = book.yes_bid() or contract.yes_bid
            contract.yes_ask = book.yes_ask() or contract.yes_ask
            contract.no_bid = book.no_bid() or contract.no_bid
            contract.no_ask = book.no_ask() or contract.no_ask
            contract.updated_ts = time.time()


class KalshiStream:
    """Websocket subscription to the public ticker / orderbook_delta channels."""

    def __init__(self, client: KalshiClient, book: MarketBook) -> None:
        self.client = client
        self.book = book
        self.ws_url = str(client.cfg.get("ws_url", "wss://external-api-ws.kalshi.com/trade-api/ws/v2"))
        self._subscribed: Set[str] = set()
        self._sent_tickers: Set[str] = set()
        self._req_id = 0
        self._no_key_warned = False
        self._task: Optional[asyncio.Task] = None
        self._stopping = False
        self.connected = False
        self.last_message_ts = 0.0
        self.last_error: Optional[str] = None
        self._sid_map: Dict[str, int] = {}

    def set_subscriptions(self, tickers: Set[str]) -> None:
        self._subscribed = set(tickers)

    async def start(self) -> None:
        self._stopping = False
        self._task = asyncio.create_task(self._run(), name="kalshi-ws")

    async def stop(self) -> None:
        self._stopping = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    def _handshake_headers(self) -> Dict[str, str]:
        if not self.client.signer:
            return {}
        # The websocket path is signed as: {timestamp}GET/trade-api/ws/v2
        return self.client.signer.headers("GET", "/trade-api/ws/v2")

    async def _run(self) -> None:
        import websockets

        delay = 3.0
        while not self._stopping:
            headers = self._handshake_headers()
            if not headers:
                # The websocket handshake needs a signed key.  Without one it
                # can never succeed, so say it ONCE and leave the REST
                # polling to do the work (it works keyless).
                if not self._no_key_warned:
                    self._no_key_warned = True
                    poll_s = float(self.client.cfg.get("poll_interval_s", 3) or 3)
                    log.warning(
                        "Kalshi websocket needs API key headers (KALSHI_API_KEY_ID + KALSHI_PRIVATE_KEY); "
                        "continuing with REST polling (%.0fs). This is optional - the key only buys faster updates.",
                        poll_s,
                    )
                if not self.client.signer and not self.client.bearer:
                    return
                await asyncio.sleep(30)
                continue
            try:
                async with websockets.connect(
                    self.ws_url, additional_headers=headers, ping_interval=20, ping_timeout=20,
                    proxy=self.client.proxy,
                ) as ws:
                    self.connected = True
                    delay = 3.0
                    log.info("Kalshi websocket connected (%s)", self.ws_url)
                    await self._send_subscribe(ws)
                    while not self._stopping:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                        except asyncio.TimeoutError:
                            raw = None
                        except websockets.ConnectionClosed:
                            raise
                        if raw is not None:
                            self.last_message_ts = time.time()
                            await self._handle(raw, ws)
                        # The contract rolls over every 15 minutes; the
                        # subscription has to follow it or the websocket
                        # keeps streaming the old (closed) market.
                        if self._subscribed != self._sent_tickers:
                            log.info(
                                "Kalshi subscription changed (%d -> %d markets); resubscribing",
                                len(self._sent_tickers), len(self._subscribed),
                            )
                            await self._send_subscribe(ws)
            except asyncio.CancelledError:
                raise
            except ImportError as exc:
                # The websocket client cannot use a socks:// proxy without
                # python-socks.  Say it once and keep the REST polling.
                self.connected = False
                self.last_error = (
                    "websocket proxy needs python-socks (pip install python-socks[asyncio]) "
                    "or use an http:// proxy instead"
                )
                if not getattr(self, "_proxy_warned", False):
                    self._proxy_warned = True
                    log.warning("Kalshi websocket: %s (%s)", self.last_error, exc)
                await asyncio.sleep(60)
            except Exception as exc:  # noqa: BLE001
                self.connected = False
                self.last_error = describe_transport_error(exc)
                log.warning("Kalshi websocket error (%s); retrying in %.0fs", self.last_error, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 1.8, 60.0)

    async def _send_subscribe(self, ws) -> None:
        if not self._subscribed:
            return
        self._req_id += 1
        payload = {
            "id": self._req_id,
            "cmd": "subscribe",
            "params": {
                "channels": ["ticker", "orderbook_delta"],
                "market_tickers": sorted(self._subscribed),
            },
        }
        try:
            await ws.send(json.dumps(payload))
            self._sent_tickers = set(self._subscribed)
        except Exception as exc:  # noqa: BLE001
            log.debug("Kalshi subscribe failed: %s", exc)

    async def _handle(self, raw: Any, ws) -> None:
        try:
            message = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return
        if not isinstance(message, dict):
            return
        kind = message.get("type")
        msg = message.get("msg") or {}
        seq = message.get("seq")

        if kind == "subscribed":
            sid = msg.get("sid")
            if sid is not None:
                self._sid_map[str(msg.get("channel"))] = int(sid)
            log.debug("Kalshi subscribed: %s", msg)
            return
        if kind == "error":
            log.warning("Kalshi stream error: %s", msg)
            return
        if kind == "ticker":
            self.book.apply_ticker(msg)
            return
        if kind == "orderbook_snapshot":
            self.book.apply_orderbook_snapshot(msg, seq)
            return
        if kind == "orderbook_delta":
            book = self.book.book(str(msg.get("market_ticker")))
            if book.seq is not None and seq is not None and int(seq) > int(book.seq) + 1:
                # Sequence gap -> our local book is stale, ask for a fresh snapshot.
                log.warning("Kalshi orderbook seq gap for %s; requesting snapshot", msg.get("market_ticker"))
                await self._request_snapshot(ws, msg.get("market_ticker"))
            self.book.apply_orderbook_delta(msg, seq)

    async def _request_snapshot(self, ws, ticker: Optional[str]) -> None:
        if not ticker:
            return
        sid = self._sid_map.get("orderbook_delta")
        self._req_id += 1
        payload = {
            "id": self._req_id,
            "cmd": "update_subscription",
            "params": {"sids": [sid] if sid is not None else [], "action": "get_snapshot"},
        }
        try:
            await ws.send(json.dumps(payload))
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------ registry
class ContractManager:
    """
    Keeps the right contract for one asset and rolls over automatically.

    A 15-minute series has one *event* per window and one *market* per
    strike minute inside it (ticker suffix -05/-10/-15).  We keep the
    latest-striking market of the window we are currently inside; when that
    window ends, the next one is picked up automatically.
    """

    def __init__(
        self,
        asset: str,
        series_ticker: str,
        client: KalshiClient,
        book: MarketBook,
        poll_interval_s: float = 2.0,
        discovery_interval_s: float = 20.0,
    ) -> None:
        self.asset = asset
        self.series_ticker = series_ticker
        self.client = client
        self.book = book
        self.poll_interval_s = poll_interval_s
        self.discovery_interval_s = discovery_interval_s
        self.current: Optional[Contract] = None
        self._last_discovery = 0.0
        self._task: Optional[asyncio.Task] = None
        self._stopping = False
        self.on_change = None
        # Why there is no contract (yet).  Kalshi sometimes does not list any
        # window of a series for hours or even a day; the log has to say
        # that instead of a vague "no market data returned".
        self.status_reason: str = ""

    @property
    def ticker(self) -> Optional[str]:
        return self.current.ticker if self.current else None

    async def start(self) -> None:
        self._stopping = False
        # Do NOT discover here: a blocked Kalshi host would delay the start
        # of the bot by the full HTTP timeout per asset.  The poll loop
        # discovers the contract a few seconds later.
        self._task = asyncio.create_task(self._poll_loop(), name=f"kalshi-poll-{self.asset}")

    async def stop(self) -> None:
        self._stopping = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    async def _poll_loop(self) -> None:
        """REST refresh of the active contract (also the fallback feed)."""
        while not self._stopping:
            try:
                await asyncio.sleep(self.poll_interval_s)
                await self.refresh_snapshot()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.debug("[%s] Kalshi poll error: %s", self.asset, exc)

    async def discover(self, force: bool = False, now: Optional[float] = None) -> Optional[Contract]:
        now = now if now is not None else time.time()
        if not force and (now - self._last_discovery) < self.discovery_interval_s:
            return self.current
        self._last_discovery = now

        markets = await self.client.get_markets(self.series_ticker, status="open", limit=100)
        if not markets:
            # Between two windows the "open" filter can come back empty.
            # Ask for the whole series and pick the window ourselves.
            markets = await self.client.get_markets(self.series_ticker, status=None, limit=100)
        if not markets:
            markets = await self._events_fallback()
        if not markets:
            # Nothing at all for this series: either the API failed, or Kalshi
            # is not listing any window of the series right now.
            error = getattr(self.client, "last_error", None)
            if error:
                self.status_reason = f"Kalshi API error: {error}"
            else:
                self.status_reason = f"Kalshi lists no window for {self.series_ticker} right now"
            return self.current

        candidates = [parse_contract(m, self.series_ticker) for m in markets if m.get("ticker")]
        # A market with quotes is a market we can actually trade against;
        # an "initialized" one (the next window) has no prices yet.
        live = [c for c in candidates if c.is_live(now) and (c.yes_ask is not None or c.yes_bid is not None)]
        if live:
            chosen = min(live, key=lambda c: (c.close_time, -c.strike_minute))
        else:
            # No live window: only switch to a future one once Kalshi has
            # published its strike - before that there is nothing to alert on.
            upcoming = [c for c in candidates if c.close_time > now and c.target_price]
            if not upcoming:
                self.status_reason = self._no_live_reason(candidates, now)
                return self.current
            chosen = min(upcoming, key=lambda c: (c.close_time, -c.strike_minute))
        self.status_reason = ""

        changed = self.current is None or chosen.ticker != self.current.ticker
        self.current = chosen
        self.book.put(chosen)
        if changed:
            log.info(
                "[%s] contract -> %s (target %s, closes in %.1f min)",
                self.asset, chosen.ticker, chosen.target_price,
                (chosen.close_time - now) / 60.0,
            )
            if self.on_change:
                self.on_change(self.asset, chosen)
        return chosen

    def _no_live_reason(self, candidates: List[Contract], now: float) -> str:
        """
        Why there is no tradeable window, in words the log can use.

        Kalshi publishes the windows of a series ahead of time, but sometimes
        it skips hours (or a whole day) - then the honest answer is "the next
        window closes at <time>", not "something went wrong".
        """
        future = [c for c in candidates if c.close_time > now]
        if not future:
            return f"no open window for {self.series_ticker} (no window left to trade)"
        next_close = min(c.close_time for c in future)
        stamp = datetime.fromtimestamp(next_close, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return f"no open window for {self.series_ticker} (next listed window closes {stamp})"

    async def _events_fallback(self) -> List[Dict[str, Any]]:
        events = await self.client.get_events(self.series_ticker, status="open", limit=20)
        markets: List[Dict[str, Any]] = []
        for event in events[:5]:
            event_ticker = event.get("event_ticker") or event.get("ticker")
            if not event_ticker:
                continue
            payload = await self.client._get(f"/events/{event_ticker}")
            markets.extend([m for m in (payload.get("markets") or []) if isinstance(m, dict)])
        return markets

    async def refresh_snapshot(self, now: Optional[float] = None) -> Optional[Contract]:
        """Refresh prices for the active contract over REST."""
        now = now if now is not None else time.time()
        if not self.current:
            await self.discover(force=True, now=now)
            return self.current
        if now >= self.current.close_time:
            await self.discover(force=True, now=now)
            return self.current
        raw = await self.client.get_market(self.current.ticker)
        if not raw:
            return self.current
        updated = parse_contract(raw, self.series_ticker)
        updated.strike_minute = self.current.strike_minute
        # Keep websocket-sourced book values when REST has none.
        if updated.yes_bid is None:
            updated.yes_bid = self.current.yes_bid
        if updated.yes_ask is None:
            updated.yes_ask = self.current.yes_ask
        if updated.no_bid is None:
            updated.no_bid = self.current.no_bid
        if updated.no_ask is None:
            updated.no_ask = self.current.no_ask
        if updated.last_price is None:
            updated.last_price = self.current.last_price
        self.current = updated
        self.book.put(updated)
        return updated
