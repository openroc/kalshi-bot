"""
The exchange rules of a 15-minute Kalshi contract (P2-1).

Everything Kalshi does with a 15-minute contract, in one place:

* **The settlement price is an official reference price**, not the price the
  bot happens to see:
    - the crypto series settle against the *CF Benchmarks RTI* - the simple
      average of the sixty one-second prices of the last minute before the
      close, rounded to two decimals,
    - the metal series settle against the *close of the one-minute Pyth metal
      index candlestick* at the open of the window.
* **The book stops accepting orders at the close**, and an order that is
  placed in the last minutes before the close can be rejected
  (``MARKET_INACTIVE``).  An entry in the last minute or two of a window is
  therefore asymmetric: the fill risk and the settlement risk do not match.
* **The settlement is finished within seconds of the close.**  Measured on the
  2026-12-17 contracts: ``settlement_ts = close + 7 s`` for the crypto series
  and ``close + 22 s`` for the metal series.
  ``expected_expiration_time = close + 5 min`` is only the deadline Kalshi
  gives itself, not the rule.
* The window of a contract is **900 seconds** and its quarters are the
  ``:00 :15 :30 :45`` that the per-window alert quota is aligned to.

The functions here only describe the rules - they never talk to the network.
The engine uses them for

* the guard that keeps new alerts away from the close
  (``settlement.min_minutes_left``),
* the warning that an exit order close to the expiry can be rejected,
* the optional booking of the official settlement
  (``settlement.use_official_result``).

The raw RTI prices need a licensed feed (the CF Benchmarks websocket is
authenticated) and the official metal index needs the ``pyth-indices``
entitlement - neither is available to this bot.  What *is* available is
Kalshi's own ``expiration_value``: the price the contract was settled
against, published with the finalized market.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

#: The length of one Kalshi 15-minute contract window.
CONTRACT_WINDOW_S = 900

#: The quarters of the contract windows: the per-window alert quota is
#: aligned to the epoch, so its buckets start at these minutes.
CONTRACT_QUARTERS = (0, 15, 30, 45)


@dataclass(frozen=True)
class SettlementRule:
    """How one series is settled."""

    key: str
    label: str
    official_reference: str
    description: str


#: The crypto series (KX*15M of btc, eth, xrp, sol, doge, bnb, hype).
CRYPTO_RULE = SettlementRule(
    key="cf_benchmarks",
    label="CF Benchmarks",
    official_reference="CF Benchmarks RTI",
    description=(
        "the crypto series settle against the CF Benchmarks RTI: the simple "
        "average of the sixty one-second prices of the last minute before "
        "the close, rounded to two decimals"
    ),
)

#: The gold series (KXGOLD15M).
GOLD_RULE = SettlementRule(
    key="pyth_gold",
    label="Pyth - Gold",
    official_reference="Pyth Metal.Index.1OZGOLD/USD",
    description=(
        "the gold series settle against the close of the one-minute Pyth "
        "metal index candlestick at the open of the window"
    ),
)

#: The silver series (KXSILVER15M).
SILVER_RULE = SettlementRule(
    key="pyth_silver",
    label="Pyth - Silver",
    official_reference="Pyth Metal.Index.SILVER/USD",
    description=(
        "the silver series settle against the close of the one-minute Pyth "
        "metal index candlestick at the open of the window"
    ),
)

#: A series the bot does not know.  It has no benchmark to name, so it is
#: not given one: the note says what Kalshi settled the contract against and
#: stops there.
UNKNOWN_RULE = SettlementRule(
    key="unknown",
    label="Kalshi",
    official_reference="Kalshi official settlement",
    description=(
        "the benchmark of this series is not known to the bot, so only the "
        "settlement of Kalshi itself is named"
    ),
)


#: The crypto series the bot follows (KX*15M of btc, eth, xrp, sol, doge,
#: bnb, hype).  They all settle against the CF Benchmarks RTI.
CRYPTO_ASSETS = ("btc", "eth", "xrp", "sol", "doge", "bnb", "hype")

#: The series that settle against a Pyth metal index.  Everything else is
#: settled against the crypto RTI - except a series this bot does not know,
#: which is left unlabelled rather than given a wrong name.
_ASSET_RULES = {"gold": GOLD_RULE, "silver": SILVER_RULE}
_TICKER_RULES = {
    "KXGOLD": GOLD_RULE,
    "KXSILVER": SILVER_RULE,
    **{f"KX{asset.upper()}": CRYPTO_RULE for asset in CRYPTO_ASSETS},
}


def rule_for_asset(asset: Any) -> SettlementRule:
    """
    The settlement rule of an asset.

    The crypto series settle against the CF Benchmarks RTI, the metal series
    against a Pyth metal index.  An asset this bot does not know gets the
    unknown rule: the official price is then labelled as the settlement of
    Kalshi, without a claim about the benchmark behind it.
    """
    text = str(asset or "").strip().lower()
    if text in _ASSET_RULES:
        return _ASSET_RULES[text]
    if text in CRYPTO_ASSETS:
        return CRYPTO_RULE
    return UNKNOWN_RULE


def rule_for_ticker(ticker: Any) -> SettlementRule:
    """
    The settlement rule of a ticker (the ticker prefix decides it).

    A ticker of a series this bot does not know gets the unknown rule, so a
    new series is never labelled with the benchmark of another one.
    """
    text = str(ticker or "").strip().upper()
    for prefix, rule in _TICKER_RULES.items():
        if text.startswith(prefix):
            return rule
    return UNKNOWN_RULE


def _to_float(value: Any) -> Optional[float]:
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


def official_reference_text(market: Optional[Mapping[str, Any]]) -> str:
    """
    The official settlement price as Kalshi wrote it ("" when unknown).

    The value is published as a string with two decimals ("45055.84"), so it
    is kept as it is: re-formatting it would only lose digits that Kalshi
    may add later.
    """
    if not isinstance(market, Mapping):
        return ""
    for key in ("expiration_value", "expiration_value_dollars"):
        if key in market:
            raw = market.get(key)
            if raw is None or isinstance(raw, bool):
                continue
            text = str(raw).strip().replace("$", "").replace(",", "")
            if text and text not in ("None", "null"):
                return text
    return ""


def official_reference_price(market: Optional[Mapping[str, Any]]) -> Optional[float]:
    """
    The official settlement price of a market: the value Kalshi settled the
    contract against.

    Kalshi publishes it as ``expiration_value`` on the finalized market (a
    string, e.g. ``"45055.84"``).  It is ``None`` while the market is still
    open - the price does not exist before the close.
    """
    if not isinstance(market, Mapping):
        return None
    for key in ("expiration_value", "expiration_value_dollars"):
        if key in market:
            value = _to_float(market.get(key))
            if value is not None:
                return value
    return None


def parse_ts(value: Any) -> Optional[float]:
    """
    Parse a Kalshi timestamp into epoch seconds.

    The API writes ISO-8601 ("2026-12-17T05:30:00Z"), older payloads used
    epoch seconds.  A broken value is ``None`` - it never raises, because a
    bad timestamp must not kill the loop.
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def settlement_delay_s(market: Optional[Mapping[str, Any]]) -> Optional[float]:
    """
    How many seconds after the close Kalshi settled the market.

    Measured on the 2026-12-17 contracts: 7 s for the crypto series, 22 s
    for the metal series.
    """
    if not isinstance(market, Mapping):
        return None
    settled_at = parse_ts(market.get("settlement_ts"))
    closed_at = parse_ts(market.get("close_time"))
    if settled_at is None or closed_at is None:
        return None
    return settled_at - closed_at


def close_guard_reason(
    minutes_left: Optional[float], min_minutes_left: float
) -> Optional[str]:
    """
    Why no new entry may be advised this close to the close.

    ``None`` means "nothing in the way".  The guard is off when
    ``min_minutes_left`` is not a positive number, and it never blocks a
    contract whose close time is unknown - an unknown close time is not a
    reason to stay silent.
    """
    limit = _to_float(min_minutes_left)
    if limit is None or limit <= 0:
        return None
    left = _to_float(minutes_left)
    if left is None or left >= limit:
        return None
    return (
        f"the contract closes in {left:.1f} min - Kalshi rejects orders "
        f"that are placed under {limit:g} min before the close "
        "(MARKET_INACTIVE)"
    )


def exit_rejection_warning(
    minutes_left: Optional[float], min_minutes_left: float
) -> Optional[str]:
    """
    The warning that an exit order close to the expiry may not fill.

    The same rule as the entry guard: the book closes at the expiry, so a
    stop order in the last minutes can be rejected and the position then
    runs into the settlement.
    """
    limit = _to_float(min_minutes_left)
    if limit is None or limit <= 0:
        return None
    left = _to_float(minutes_left)
    if left is None or left >= limit:
        return None
    return (
        f"only {left:.1f} min left: Kalshi rejects orders close to the "
        "expiry (MARKET_INACTIVE), so an exit order may not fill - holding "
        "to expiry is the safer choice"
    )


def window_problem(alert_window_s: Any) -> Optional[str]:
    """
    Why the per-window alert quota does not line up with the contracts.

    The quota buckets are aligned to the epoch, so they start at :00, :15,
    :30 and :45 - the quarters of the Kalshi 15-minute contracts - only
    while the window is a whole number of contract windows (900 s, 1800 s,
    ...).  With 900 s every bucket is exactly one contract window.
    """
    window = _to_float(alert_window_s)
    if window is None:
        return "the alert window is not a number"
    if window <= 0:
        return "the alert window must be a positive number of seconds"
    if window % CONTRACT_WINDOW_S != 0:
        return (
            f"the alert window is {window:g} s, but a Kalshi 15-minute "
            f"contract is {CONTRACT_WINDOW_S} s - the per-window quota then "
            "does not line up with the contract quarters (:00/:15/:30/:45)"
        )
    return None


def reference_note(
    market: Optional[Mapping[str, Any]], rule: Optional[SettlementRule] = None
) -> str:
    """
    A short note about the official settlement price ("" when unknown).

    It goes into the ``notes`` column of the journal: the journal keeps its
    21 columns, so the official price travels as text next to the marker
    that says where the outcome came from.
    """
    price = official_reference_text(market)
    if not price:
        return ""
    if rule is None:
        rule = rule_for_ticker((market or {}).get("ticker", ""))
    return f"official reference {price} ({rule.official_reference})"
