"""
Where the numbers of the journal come from (P0-1 and P0-2).

Two questions are answered here, and both of them used to be invisible in the
P/L.

**Which reference price settled the contract?**  Kalshi settles the ``KX*15M``
series against its own reference: the CF Benchmarks RTI for the crypto
series, a Pyth index for the metals.  The bot reads its own Pyth feed
(``CRYPTO.*/USD``, ``Metal.XAU/USD``, ``Metal.XAG/USD``).  For the crypto
series the two are different sources, and for the metals they are two
*different Pyth indices* - the official metal settlement uses
``Metal.Index.1OZGOLD/USD`` and ``Metal.Index.SILVER/USD`` while the bot
reads ``Metal.XAU/USD`` and ``Metal.XAG/USD``.  That difference is the basis
gap the reconciliation measures (0.16% - 1.70% over the samples that have
been reconciled, against a price move of 0.1% - 0.35% that the setups react
to).

**How was the take profit filled?**  It was not filled - it was *modelled*.
The journal books a take profit at exactly the target price the alert asked
for, whenever the bot saw an ask at or above the target.  The alert journal
writes the top of the book (``yes_bid`` / ``yes_ask`` / ``no_bid`` /
``no_ask`` and the volume) but **not the depth**, so there is no record of how
much size was available at the target price.  A take profit is therefore a
model fill: the assumption is that one contract could have been bought or sold
at the target price, and nothing in the recorded data can confirm or refute
that.  Since the depth capture (:mod:`k15m.depth`) the book is read around
every entry and every take profit into its own sidecar file, so the question
can be answered for the alerts of the future - the alerts of the past keep
their unknown verdict.

This module makes both facts explicit and machine readable instead of
leaving them buried in the P/L.  It does not change the journal format, does
not talk to Kalshi and does not trade.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Union

# ------------------------------------------------------------------ the fill models

#: The take profit was booked at the target price the alert asked for.  This
#: is the paper assumption, not a fill.
FILL_MODEL_TP_TARGET = "tp_at_target_price"

#: The take profit was booked at the ask the bot actually saw (``odds_at_tp``).
#: Still not a fill - the size at that price is unknown - but the price is at
#: least an observed quote and not the target.
FILL_MODEL_TP_OBSERVED = "tp_at_observed_ask"

#: The contract was settled at the expiry.  No order was placed, so there is
#: nothing to fill.
FILL_MODEL_SETTLED = "settled_at_expiry"

#: The alert is still open.
FILL_MODEL_OPEN = "still_open"

TP_FILL_NOTE = (
    "model fill - the journal books the exit at the target price.  The "
    "alert journal keeps the top of the book but no depth, so the size that "
    "was available at the target price is unknown and the fill cannot be "
    "verified there; the depth of the alerts fired from now on is written to "
    "the sidecar (k15m/depth.py)."
)

SETTLED_FILL_NOTE = (
    "settled at the expiry - no order was placed, there is no fill to verify."
)


# --------------------------------------------------------------- the settlement sources

@dataclass(frozen=True)
class SettlementSource:
    """
    The reference price one series is settled against.

    * ``official_reference`` - what Kalshi settles the contract against.
    * ``bot_reference`` - what the bot reads to decide that it hit its
      take profit or that it won.
    """

    key: str
    label: str
    official_reference: str
    bot_reference: str
    description: str

    @property
    def same_reference(self) -> bool:
        """Do the bot and Kalshi read the same reference price?"""
        return self.official_reference == self.bot_reference


#: The crypto series (``KX*15M`` of btc, eth, xrp, sol, doge, bnb, hype).
CF_BENCHMARKS = SettlementSource(
    key="cf_benchmarks",
    label="CF Benchmarks",
    official_reference="CF Benchmarks RTI",
    bot_reference="Pyth CRYPTO.*/USD",
    description=(
        "the crypto series settle against the CF Benchmarks RTI - the average "
        "of the 60 one minute prices of the last minute before the close - "
        "while the bot reads the Pyth crypto feed.  Two different references, "
        "so the bot's own verdict can differ from the official one."
    ),
)

#: The gold series (``KXGOLD15M``).
PYTH_GOLD = SettlementSource(
    key="pyth_gold",
    label="Pyth - Gold",
    official_reference="Pyth Metal.Index.1OZGOLD/USD",
    bot_reference="Pyth Metal.XAU/USD",
    description=(
        "the gold series settle against a Pyth index: the official one is "
        "Metal.Index.1OZGOLD/USD, the bot reads Metal.XAU/USD.  Two different "
        "indices of the same metal."
    ),
)

#: The silver series (``KXSILVER15M``).
PYTH_SILVER = SettlementSource(
    key="pyth_silver",
    label="Pyth - Silver",
    official_reference="Pyth Metal.Index.SILVER/USD",
    bot_reference="Pyth Metal.XAG/USD",
    description=(
        "the silver series settle against a Pyth index: the official one is "
        "Metal.Index.SILVER/USD, the bot reads Metal.XAG/USD.  Two different "
        "indices of the same metal."
    ),
)

#: The source of every series that is not a metal.
DEFAULT_SOURCE = CF_BENCHMARKS

#: The assets that settle against a Pyth index instead of the crypto RTI.
ASSET_SOURCES: Dict[str, SettlementSource] = {
    "gold": PYTH_GOLD,
    "silver": PYTH_SILVER,
}

#: The ticker prefix of the metal series - used when a row has no asset.
TICKER_SOURCES: Dict[str, SettlementSource] = {
    "KXGOLD": PYTH_GOLD,
    "KXSILVER": PYTH_SILVER,
}


def source_for_asset(asset: Any) -> SettlementSource:
    """The settlement source of an asset."""
    name = str(asset or "").strip().lower()
    return ASSET_SOURCES.get(name, DEFAULT_SOURCE)


def source_for_row(row: Dict[str, str]) -> SettlementSource:
    """
    The settlement source of a journal row.

    The asset column is the primary key; the ticker prefix is the fallback
    for rows that do not carry an asset.
    """
    asset = str(row.get("asset", "") or "").strip().lower()
    if asset:
        return source_for_asset(asset)
    ticker = str(row.get("ticker", "") or "").strip().upper()
    for prefix, source in TICKER_SOURCES.items():
        if ticker.startswith(prefix):
            return source
    return DEFAULT_SOURCE


def describe_sources() -> List[str]:
    """One line per settlement source - for the reports."""
    seen: List[SettlementSource] = []
    for source in (CF_BENCHMARKS, PYTH_GOLD, PYTH_SILVER):
        if source not in seen:
            seen.append(source)
    lines: List[str] = []
    for source in seen:
        lines.append(
            f"  {source.label}: official = {source.official_reference}, "
            f"bot = {source.bot_reference}"
        )
    return lines


# ------------------------------------------------------------------- the fill model

@dataclass(frozen=True)
class FillModel:
    """
    How the outcome of one alert was produced.

    * ``model`` - one of the ``FILL_MODEL_*`` constants.
    * ``price_source`` - where the price of the exit came from
      (``target``, ``observed``, ``settlement`` or ``none``).
    * ``depth_verified`` - was the fill checked against the order book depth?
      It cannot be today: the recorder does not write the depth.
    """

    model: str
    price_source: str
    price_cents: Optional[Union[int, Decimal]]
    depth_verified: bool
    note: str

    @property
    def is_model_fill(self) -> bool:
        """Is the booked exit an assumption rather than a fill?"""
        return self.model in (FILL_MODEL_TP_TARGET, FILL_MODEL_TP_OBSERVED)


def _int(value: Any) -> Optional[int]:
    try:
        text = str(value).strip()
        if not text:
            return None
        return int(round(float(text)))
    except (TypeError, ValueError):
        return None


def _dec(value: Any) -> Optional[Decimal]:
    """A number as a Decimal - the depth carries sub-cent prices."""
    if value is None or isinstance(value, bool):
        return None
    try:
        text = str(value).strip()
        if not text:
            return None
        return Decimal(text)
    except (TypeError, ValueError, ArithmeticError):
        return None


def classify_fill(row: Dict[str, str]) -> FillModel:
    """
    Classify how the outcome of a journal row was produced.

    A take profit is a *model fill*: the price is the target of the alert, and
    the size that was available at that price is not in the recorded data.
    """
    outcome = str(row.get("outcome", "") or "").strip().lower()
    if outcome == "tp":
        target = _int(row.get("tp_target_cents"))
        observed = _int(row.get("odds_at_tp"))
        if observed is not None:
            return FillModel(
                model=FILL_MODEL_TP_OBSERVED,
                price_source="observed",
                price_cents=observed,
                depth_verified=False,
                note=TP_FILL_NOTE,
            )
        return FillModel(
            model=FILL_MODEL_TP_TARGET,
            price_source="target",
            price_cents=target,
            depth_verified=False,
            note=TP_FILL_NOTE,
        )
    if outcome in ("win", "loss"):
        return FillModel(
            model=FILL_MODEL_SETTLED,
            price_source="settlement",
            price_cents=_int(row.get("settlement_price")),
            depth_verified=True,
            note=SETTLED_FILL_NOTE,
        )
    return FillModel(
        model=FILL_MODEL_OPEN,
        price_source="none",
        price_cents=None,
        depth_verified=False,
        note="the alert is still open.",
    )


#: Does the recorder write the order book depth into the alert journal?  It
#: does not: the ``market`` record holds the top of the book and the volume,
#: but no levels.  The journal keeps its 21 columns on purpose, so the depth
#: lives in its own sidecar file (see :mod:`k15m.depth`).
DEPTH_RECORDED = False

DEPTH_REASON = (
    "the recorder writes yes_bid/yes_ask/no_bid/no_ask and the volume, but no "
    "order book levels - there is no record of the size that was available at "
    "the take profit price"
)

#: Is the depth captured at all?  Yes - since the depth capture was added the
#: book is read around every entry and every take profit and written to its
#: own file (k15m/depth.py).  What is still missing is the depth *of the past*:
#: the alerts that were fired before the capture existed have none, and the
#: take profit is still booked from the target price.
DEPTH_SIDECAR = True

DEPTH_SIDECAR_NOTE = (
    "the depth of the book is captured in a sidecar file (k15m/depth.py, "
    "logs/depth.csv) around every entry and every take profit.  The journal "
    "keeps its 21 columns, so the alerts of the past have no depth at all and "
    "the take profit is still booked from the target price - the fill is a "
    "model fill until the exit is booked from the depth itself."
)


def verify_fill_against_depth(
    fill: FillModel,
    depth: Optional[Dict[str, Any]],
    contracts: int = 1,
) -> Dict[str, Any]:
    """
    Check a model fill against a depth sample.

    ``depth`` is what a depth recorder would hand over for the price of the
    exit::

        {"price_cents": 26, "size": 3}

    The prices are read as :class:`decimal.Decimal`: the books of these markets
    have a sub-cent tick, so a price of 26.40c is not 26c.  The sizes are the
    number of contracts and may be fractional as well.

    The verdict is one of:

    * ``fillable`` - there was size at (at least) the price of the exit;
    * ``not_fillable`` - there was not enough size, or the price was worse;
    * ``unknown`` - there is no depth sample, which is the state of every
      alert in the journal today.
    """
    if depth is None:
        return {
            "verdict": "unknown",
            "reason": DEPTH_REASON,
            "available_size": None,
        }
    price = _dec(depth.get("price_cents"))
    size = _dec(depth.get("size"))
    if price is None or size is None:
        return {
            "verdict": "unknown",
            "reason": "the depth sample does not carry a price and a size",
            "available_size": size,
        }
    required = fill.price_cents
    if required is not None and price < Decimal(str(required)):
        return {
            "verdict": "not_fillable",
            "reason": f"the depth was {price}c, the exit needed {required}c",
            "available_size": size,
        }
    if size < Decimal(contracts):
        return {
            "verdict": "not_fillable",
            "reason": f"only {size} contract(s) were on the book, {contracts} needed",
            "available_size": size,
        }
    return {
        "verdict": "fillable",
        "reason": f"{size} contract(s) were available at {price}c",
        "available_size": size,
    }


# ------------------------------------------------------------- the sidecar columns

#: The provenance columns of the reconciliation sidecar.  They are appended
#: after the existing columns, so an older reader of the sidecar keeps
#: working.
PROVENANCE_COLUMNS = (
    "settlement_source",
    "official_reference",
    "bot_reference",
    "same_reference",
    "fill_model",
    "fill_price_cents",
    "fill_price_source",
    "depth_verified",
    "provenance_note",
)


def annotate(row: Dict[str, str]) -> Dict[str, str]:
    """The provenance of one journal row, as the sidecar columns."""
    source = source_for_row(row)
    fill = classify_fill(row)
    return {
        "settlement_source": source.label,
        "official_reference": source.official_reference,
        "bot_reference": source.bot_reference,
        "same_reference": "yes" if source.same_reference else "no",
        "fill_model": fill.model,
        "fill_price_cents": "" if fill.price_cents is None else str(fill.price_cents),
        "fill_price_source": fill.price_source,
        "depth_verified": "yes" if fill.depth_verified else "no",
        "provenance_note": fill.note,
    }


def fill_model_counts(rows: Sequence[Dict[str, str]]) -> Dict[str, int]:
    """How many alerts of each fill model a journal holds."""
    counts: Dict[str, int] = {
        FILL_MODEL_TP_TARGET: 0,
        FILL_MODEL_TP_OBSERVED: 0,
        FILL_MODEL_SETTLED: 0,
        FILL_MODEL_OPEN: 0,
    }
    for row in rows:
        counts[classify_fill(row).model] += 1
    return counts
