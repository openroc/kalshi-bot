"""
Read-only settlement reconciliation (bot verdict vs. Kalshi's official result).

Why this exists
---------------
The bot decides win/loss from its *own* price reading at the close - the
Pyth spot feed.  Kalshi decides the official result from its own reference
price: the CF Benchmarks 60 second average for the crypto series and a
Pyth index print for the metals (``Metal.Index.1OZGOLD/USD`` for
``KXGOLD15M``, ``Metal.Index.SILVER/USD`` for ``KXSILVER15M``).  The two
references are not identical, and the measured basis (0.16% - 1.70% over the
baseline and today's samples) is *larger* than the price move the setups
trigger on (0.1% - 0.35%).  A trade that ended 0.2% away from the target can
therefore be booked as a loss by the bot and settled as a win by Kalshi - or
the other way round.

This module asks Kalshi what the official result was and compares it with
what the journal says.  It is strictly read-only:

* one ``GET /markets/{ticker}`` per settled contract, through the same
  :class:`~k15m.kalshi.KalshiClient` the bot uses, so the client's
  ``_assert_read_only`` guard applies to every call;
* nothing is written back into the alert journal - the comparison is written
  to a sidecar file (``logs/reconciliation.csv``) so the journal format
  stays untouched;
* no order, portfolio or cancellation endpoint is ever touched.

    python -m k15m.reconcile
    python -m k15m.reconcile --logbook logs/alerts.csv --include-tp
    python -m k15m.reconcile --json

The journal is the source of truth for *what the bot did*; Kalshi is the
source of truth for *what actually happened*.  Where they disagree, the
journal's win/loss labels are wrong and every P/L number derived from them
is wrong by the same amount.

The fees
--------
The P/L of the journal is gross - Kalshi charges a quadratic fee on every
matched trade (see :mod:`k15m.fees`).  Every row of the sidecar therefore
also carries what the trade would have cost after the fee, for a direct
member and for a non-direct member, and what the row is worth after it.
Those columns are *appended* to the sidecar, so a consumer of the older
columns keeps working.

A take-profit exit is closed before the expiry, so it has two different
values and they are kept apart: what the exit booked (with the fee of the
exit leg) and what the position would have been worth if it had been held
to the expiry (with the fee of the entry leg only - there is no settlement
fee).  The two are never added together.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

try:  # optional dependency, only needed for the .env file
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # noqa: BLE001
    pass


# ---------------------------------------------------------------- helpers

def _num(value: Any) -> Optional[float]:
    """Parse a number out of a journal cell; None when it is empty or broken."""
    try:
        text = str(value).strip()
        if not text:
            return None
        return float(text)
    except (TypeError, ValueError):
        return None


def _dec(value: Any) -> Optional[Decimal]:
    """
    Parse a price out of a journal cell as a Decimal.

    The books of these markets have a sub-cent tick, so a price of 45.20c is
    not 45c - and half a cent is enough to turn a "fillable" exit into a
    "not fillable" one.  The prices that are compared against the depth are
    therefore never rounded to a whole cent.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        text = str(value).strip()
        if not text:
            return None
        return Decimal(text)
    except (InvalidOperation, TypeError, ValueError, ArithmeticError):
        return None


def _pct(value: Optional[float]) -> str:
    if value is None:
        return "-"
    return f"{value:+.3f}"


def _cents(value: Optional[float]) -> str:
    if value is None:
        return "-"
    return f"{value:+.0f}c"


def read_rows(path: str | Path) -> List[Dict[str, str]]:
    """Read the journal (same helper the P/L report uses)."""
    from .report import read_rows as _read_rows

    return _read_rows(path)


# --------------------------------------------------------------- verdicts

def traded_side(row: Dict[str, str]) -> Optional[str]:
    """The side the bot bought: 'yes' or 'no'."""
    direction = str(row.get("direction", "") or "").strip().lower()
    if direction in ("yes", "no"):
        return direction
    return None


def bot_winning_side(row: Dict[str, str]) -> Optional[str]:
    """
    Which side won, according to the bot.

    Mirrors ``engine.py``: a YES position wins when the settlement price is
    at or above the target, a NO position wins when it is below it.  Only
    rows the bot actually settled (win/loss) produce a verdict - a take
    profit exit was closed before the expiry and carries no verdict.
    """
    outcome = str(row.get("outcome", "") or "").strip().lower()
    if outcome not in ("win", "loss"):
        return None
    price = _num(row.get("settlement_price"))
    target = _num(row.get("target_price"))
    if price is None or target is None:
        return None
    side = traded_side(row)
    if side is None:
        return None
    # The same comparison the engine uses, and then the side that won:
    # the traded side when the position won, the opposite one when it lost.
    won = price >= target if side == "yes" else price < target
    if won:
        return side
    return "no" if side == "yes" else "yes"


def official_result(market: Dict[str, Any]) -> Optional[str]:
    """Kalshi's official result for a settled market: 'yes', 'no' or None."""
    raw = market.get("result")
    if raw is None:
        return None
    text = str(raw).strip().lower()
    return text if text in ("yes", "no") else None


def official_target(market: Dict[str, Any]) -> Optional[float]:
    """
    Kalshi's own target price for the contract.

    For a "price up in the next 15 minutes" market this is ``floor_strike``
    (the "Target Price" printed in the contract subtitle).  ``cap_strike`` is
    only used as a fallback for the mirrored "price down" markets.
    """
    for key in ("floor_strike", "cap_strike"):
        value = market.get(key)
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


# ------------------------------------------------------------- comparison

def _round2(value: Optional[Decimal]) -> Optional[float]:
    """A fee amount as a number with two decimals (``None`` when there is none)."""
    if value is None:
        return None
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def compare_row(
    row: Dict[str, str],
    market: Dict[str, Any],
    depth_index: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Compare one journal row with Kalshi's official market state.

    The returned dict is flat so it can be written to a CSV as is.  The fee
    columns are appended at the end: the columns that were there before keep
    their name, their order and their meaning.  The provenance columns and
    the depth columns come after them, in that order.
    """
    ticker = str(row.get("ticker", "") or "")
    outcome = str(row.get("outcome", "") or "").strip().lower()
    entry = _num(row.get("entry_ask_cents"))
    booked_pnl = _num(row.get("pnl_cents"))
    settlement = _num(row.get("settlement_price"))
    journal_target = _num(row.get("target_price"))
    kalshi_target = official_target(market)
    official = official_result(market)
    bot_side = bot_winning_side(row)
    side = traded_side(row)

    basis_gap = None
    reference = kalshi_target if kalshi_target is not None else journal_target
    if settlement is not None and reference:
        basis_gap = (settlement - reference) / reference * 100.0

    target_match = None
    if journal_target is not None and kalshi_target is not None:
        target_match = abs(journal_target - kalshi_target) <= max(1e-9, abs(kalshi_target) * 1e-9)

    # A verdict exists only for rows the bot settled to expiry.
    match = None
    if bot_side is not None and official is not None:
        match = bot_side == official

    # What the P/L would have been if Kalshi's official result had been used.
    corrected_pnl = booked_pnl
    if match is False and side is not None and official is not None and entry is not None:
        corrected_pnl = (100.0 - entry) if official == side else -entry

    # Counterfactual for a take-profit exit: the position was closed before
    # the expiry, so it carries no verdict.  Kalshi's official result tells us
    # what the position would have been worth if it had been held to the end.
    expiry_pnl = None
    if outcome == "tp" and side is not None and official is not None and entry is not None:
        expiry_pnl = (100.0 - entry) if official == side else -entry

    result = {
        "alert_ts_iso": str(row.get("alert_ts_iso", "") or ""),
        "asset": str(row.get("asset", "") or ""),
        "setup": str(row.get("setup", "") or ""),
        "ticker": ticker,
        "direction": side or "",
        "entry_ask_cents": entry,
        "outcome": outcome,
        "booked_pnl_cents": booked_pnl,
        "corrected_pnl_cents": corrected_pnl,
        "expiry_pnl_if_held_cents": expiry_pnl,
        "settlement_price": settlement,
        "journal_target": journal_target,
        "kalshi_target": kalshi_target,
        "target_match": target_match,
        "bot_side": bot_side or "",
        "official_side": official or "",
        "match": match,
        "basis_gap_pct": basis_gap,
        "market_status": str(market.get("status", "") or ""),
        "error": str(market.get("_error", "") or ""),
    }
    result.update(fee_columns(row, result))
    provenance = provenance_columns(row)
    entry, exit_sample = depth_samples(row, depth_index)
    depth = depth_columns(row, entry, exit_sample)
    # The provenance column says whether the fill was checked against the
    # depth: it can only be "yes" when the depth says the exit was fillable.
    if depth.get("depth_fill_verdict") == "fillable":
        provenance["depth_verified"] = "yes"
    result.update(provenance)
    result.update(depth)
    return result


def provenance_columns(row: Dict[str, str]) -> Dict[str, Any]:
    """
    The provenance of one journal row - appended to the sidecar.

    Where the settlement came from, which fill model produced the outcome and
    whether the fill could be checked against the depth of the book.
    """
    from . import provenance as _provenance

    return dict(_provenance.annotate(row))


def depth_samples(
    row: Dict[str, str],
    depth_index: Optional[Any] = None,
) -> Any:
    """
    The depth samples of one row: the one of the entry and the one of the exit.

    Both are ``None`` when the depth sidecar holds nothing for that ticker -
    which is the case for every alert that was fired before the capture was
    switched on.

    Only a **take profit** has an exit to fill: a contract that was settled
    at the expiry was never sold into a book, so no exit sample is looked up
    for it.  Looking one up would find the exit of a *later* alert of the
    same ticker and would say that a settled contract had an exit.
    """
    if depth_index is None:
        return None, None
    ticker = str(row.get("ticker", "") or "").strip()
    ts = _row_ts(row)
    outcome = str(row.get("outcome", "") or "").strip().lower()
    try:
        from .depth import row_ts as depth_row_ts

        entry = depth_index.entry_for(ticker, ts)
        if outcome != "tp":
            return entry, None
        # The exit sample is looked up from the entry sample of the *same*
        # alert: the exit of a position is booked after its entry, and a
        # ticker that is alerted twice has two entries and two exits.
        anchor = depth_row_ts(entry) if entry is not None else None
        # The position could not have outlived the expiry of its contract.
        until = None
        minutes = _num(row.get("minutes_left"))
        if ts is not None and minutes:
            until = ts + minutes * 60.0 + 60.0
        try:
            exit_sample = depth_index.exit_for(ticker, ts, after=anchor, until=until)
        except TypeError:
            exit_sample = depth_index.exit_for(ticker, ts)
    except Exception:  # noqa: BLE001 - a broken sidecar must not break the report
        return None, None
    return entry, exit_sample


def _row_ts(row: Dict[str, str]) -> Optional[float]:
    """The alert time of a journal row."""
    from .report import parse_ts

    ts = parse_ts(row.get("alert_ts"))
    if ts is None:
        ts = parse_ts(row.get("alert_ts_iso"))
    return ts


def depth_columns(
    row: Dict[str, str],
    entry: Optional[Dict[str, str]] = None,
    exit_row: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    The depth of the traded side - appended to the sidecar.

    The entry sample is what the book looked like when the alert fired, the
    exit sample what it looked like when the take profit was booked.  The
    verdict answers the question of P0-1: was there size behind the price the
    exit was booked at?

    A settled contract has no exit to fill, so its verdict is
    ``not_applicable`` - the depth of the entry is still written down.
    """
    from . import provenance as _provenance
    from .depth import row_sample

    direction = str(row.get("direction", "") or "").strip().upper()
    entry_sample = row_sample(entry, direction, kind="entry")
    exit_sample = row_sample(exit_row, direction, kind="exit")
    outcome = str(row.get("outcome", "") or "").strip().lower()

    verdict = "not_applicable"
    note = "the contract was settled at the expiry - there is no exit to fill."
    if outcome == "tp":
        # The exit was booked at the target price of the alert.  The price
        # keeps its sub-cent tick: a target of 45.20c is not 45c.
        required = _dec(row.get("tp_target_cents"))
        if required is None:
            required = _dec(row.get("odds_at_tp"))
        fill = _provenance.FillModel(
            model=_provenance.FILL_MODEL_TP_OBSERVED,
            price_source="target",
            price_cents=required,
            depth_verified=False,
            note="",
        )
        checked = _provenance.verify_fill_against_depth(fill, exit_sample)
        verdict = checked["verdict"]
        note = checked["reason"]

    return {
        "depth_entry_recorded": "yes" if entry else "no",
        "depth_entry_price_cents": "" if not entry_sample else entry_sample["price_cents"],
        "depth_entry_size": "" if not entry_sample else entry_sample["size"],
        "depth_exit_recorded": "yes" if exit_row else "no",
        "depth_exit_price_cents": "" if not exit_sample else exit_sample["price_cents"],
        "depth_exit_size": "" if not exit_sample else exit_sample["size"],
        "depth_fill_verdict": verdict,
        "depth_fill_note": note,
    }


def fee_columns(
    row: Dict[str, str],
    result: Dict[str, Any],
) -> Dict[str, Any]:
    """
    The fee columns of one row - appended to the sidecar, never in front of
    the columns that were there before.

    The P/L that the fee is taken off is the *corrected* P/L (the official
    one) when there is a verdict, and the booked P/L of the take-profit exit
    otherwise.  The counterfactual of a take-profit exit - what the position
    would have been worth if it had been held to the expiry - is a
    settlement, so it carries the fee of the entry leg only.
    """
    from .fees import (
        DIRECT_MEMBER,
        DIRECT_MEMBER_MAKER_EXIT,
        NON_DIRECT_MEMBER,
        row_fees,
    )

    pnl = result.get("corrected_pnl_cents")
    if pnl is None:
        pnl = result.get("booked_pnl_cents")

    direct = row_fees(row, DIRECT_MEMBER)
    non_direct = row_fees(row, NON_DIRECT_MEMBER)
    maker_exit = row_fees(row, DIRECT_MEMBER_MAKER_EXIT)

    def _net(pnl_value: Optional[float], fee_value: Decimal) -> Optional[float]:
        if pnl_value is None:
            return None
        return _round2(Decimal(str(pnl_value)) - fee_value)

    expiry = result.get("expiry_pnl_if_held_cents")
    entry_fee = direct["entry_fee_cents"]

    return {
        "fee_entry_cents_direct": _round2(direct["entry_fee_cents"]),
        "fee_exit_cents_direct": _round2(direct["exit_fee_cents"]),
        "fee_total_cents_direct": _round2(direct["total_fee_cents"]),
        "net_pnl_cents_direct": _net(pnl, direct["total_fee_cents"]),
        # The take-profit counterfactual: a settlement, no exit leg.
        "net_expiry_pnl_cents_direct": _net(expiry, entry_fee),
        "fee_total_cents_non_direct": _round2(non_direct["total_fee_cents"]),
        "net_pnl_cents_non_direct": _net(pnl, non_direct["total_fee_cents"]),
        "fee_total_cents_direct_maker_exit": _round2(maker_exit["total_fee_cents"]),
        "net_pnl_cents_direct_maker_exit": _net(pnl, maker_exit["total_fee_cents"]),
    }


def summarize(comparisons: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate the comparison into counters and P/L totals."""
    settled = [c for c in comparisons if c["match"] is not None]
    agree = [c for c in settled if c["match"] is True]
    disagree = [c for c in settled if c["match"] is False]

    def _total(rows: Iterable[Dict[str, Any]], key: str) -> float:
        return sum(float(c.get(key) or 0.0) for c in rows)

    by_asset: Dict[str, Dict[str, int]] = {}
    for c in settled:
        entry = by_asset.setdefault(c["asset"], {"checked": 0, "agree": 0, "disagree": 0})
        entry["checked"] += 1
        entry["agree" if c["match"] else "disagree"] += 1

    tp_rows = [c for c in comparisons if c["outcome"] == "tp" and c["official_side"]]
    tp_right = [c for c in tp_rows if c["official_side"] == c["direction"]]
    tp_booked = _total(tp_rows, "booked_pnl_cents")
    tp_held = _total(tp_rows, "expiry_pnl_if_held_cents")
    journal_total = _total(
        [c for c in comparisons if c["booked_pnl_cents"] is not None], "booked_pnl_cents"
    )
    # A contract that Kalshi has not finalized yet cannot be judged.  It is
    # not an error - running the tool again later resolves it.
    pending = [
        c for c in comparisons
        if not c["official_side"] and not c["error"] and c["outcome"] in ("win", "loss")
    ]

    # What the sample is worth after the fee.  The corrected P/L of a settled
    # row is the official one, the P/L of a take-profit exit is what the exit
    # booked - the two are never mixed.
    def _net_total(rows: Iterable[Dict[str, Any]], key: str) -> float:
        return sum(float(c.get(key) or 0.0) for c in rows)

    valued = [c for c in comparisons if c.get("net_pnl_cents_direct") is not None]

    return {
        "settled_checked": len(settled),
        "agree": len(agree),
        "disagree": len(disagree),
        "booked_pnl_cents": _total(settled, "booked_pnl_cents"),
        "corrected_pnl_cents": _total(settled, "corrected_pnl_cents"),
        "by_asset": by_asset,
        "tp_rows": len(tp_rows),
        "tp_direction_right": len(tp_right),
        "tp_direction_wrong": len(tp_rows) - len(tp_right),
        "tp_booked_pnl_cents": tp_booked,
        "tp_held_pnl_cents": tp_held,
        "tp_saved_cents": tp_booked - tp_held,
        "journal_total_pnl_cents": journal_total,
        "pending": len(pending),
        "pending_pnl_cents": _total(pending, "booked_pnl_cents"),
        "unresolved": len([c for c in comparisons if not c["official_side"] and not c["error"]]),
        "errors": len([c for c in comparisons if c["error"]]),
        # What the sample is worth after the fee.
        "fee_total_cents_direct": _net_total(valued, "fee_total_cents_direct"),
        "net_pnl_cents_direct": _net_total(valued, "net_pnl_cents_direct"),
        "settled_net_pnl_cents_direct": _net_total(
            [c for c in valued if c.get("match") is not None], "net_pnl_cents_direct"),
        "net_pnl_cents_non_direct": _net_total(valued, "net_pnl_cents_non_direct"),
        "net_pnl_cents_direct_maker_exit": _net_total(
            valued, "net_pnl_cents_direct_maker_exit"),
        "fee_total_cents_non_direct": _net_total(valued, "fee_total_cents_non_direct"),
        # The take-profit exits, each on its own: the booked exit (with the fee
        # of the exit leg) and the counterfactual of holding to the expiry
        # (a settlement, so the entry leg only).
        "tp_net_booked_cents_direct": _net_total(tp_rows, "net_pnl_cents_direct"),
        "tp_net_held_cents_direct": _net_total(tp_rows, "net_expiry_pnl_cents_direct"),
        "valued_rows": len(valued),
    }


# ---------------------------------------------------------------- fetching

async def fetch_markets(
    client: Any,
    tickers: Sequence[str],
    delay_s: float = 0.25,
) -> Dict[str, Dict[str, Any]]:
    """
    Fetch the official state of every ticker.

    One request at a time with a small pause, so the reconciliation stays
    well inside the read rate limit even on a shared connection.
    """
    out: Dict[str, Dict[str, Any]] = {}
    for ticker in tickers:
        try:
            out[ticker] = await client.get_market(ticker)
        except Exception as exc:  # noqa: BLE001 - a failed lookup must not kill the run
            out[ticker] = {"_error": str(exc)}
        if delay_s:
            await asyncio.sleep(delay_s)
    return out


# --------------------------------------------------------------- printing

def format_reconciliation(comparisons: Sequence[Dict[str, Any]]) -> List[str]:
    """The per-trade comparison table."""
    lines = [
        f"{'TIME':19} {'ASSET/SETUP':16} {'DIR':4} {'ENTRY':>5} {'BOOKED':>7} "
        f"{'BOT':>5} {'KALSHI':>6} {'MATCH':>6} {'BASIS%':>8}  TICKER",
    ]
    for c in comparisons:
        match = "" if c["match"] is None else ("yes" if c["match"] else "MISMATCH")
        lines.append(
            f"{c['alert_ts_iso'][:19]:19} "
            f"{c['asset'] + '/' + c['setup']:16} "
            f"{c['direction'].upper():4} "
            f"{_cents(c['entry_ask_cents']):>5} "
            f"{_cents(c['booked_pnl_cents']):>7} "
            f"{c['bot_side'] or '-':>5} "
            f"{c['official_side'] or '-':>6} "
            f"{match:>6} "
            f"{_pct(c['basis_gap_pct']):>8}  "
            f"{c['ticker']}"
            + (f"  ERR {c['error'][:40]}" if c["error"] else "")
        )
    return lines


def format_summary(summary: Dict[str, Any]) -> List[str]:
    lines = [
        "",
        "== Reconciliation summary (read-only) ==",
        f"settled trades checked : {summary['settled_checked']}",
        f"agree with Kalshi      : {summary['agree']}",
        f"disagree with Kalshi   : {summary['disagree']}",
        f"settled P/L (booked)   : {_cents(summary['booked_pnl_cents'])}",
        f"settled P/L (official) : {_cents(summary['corrected_pnl_cents'])}",
    ]
    if summary.get("valued_rows"):
        lines.append("")
        lines.append("after the official fee:")
        lines.append(
            f"  settled P/L (official, direct member) : "
            f"{_cents(summary.get('settled_net_pnl_cents_direct', 0))}"
        )
        lines.append(
            f"  the whole sample (direct member)       : "
            f"{_cents(summary.get('net_pnl_cents_direct', 0))}"
            f"  (fees {_cents(summary.get('fee_total_cents_direct', 0))})"
        )
        lines.append(
            f"  the whole sample (non-direct member)   : "
            f"{_cents(summary.get('net_pnl_cents_non_direct', 0))}"
            f"  (fees {_cents(summary.get('fee_total_cents_non_direct', 0))})"
        )
        lines.append(
            f"  the whole sample (maker exit)           : "
            f"{_cents(summary.get('net_pnl_cents_direct_maker_exit', 0))}"
        )
    if summary["by_asset"]:
        lines.append("")
        lines.append(f"{'ASSET':12} {'CHECKED':>8} {'AGREE':>6} {'DISAGREE':>9}")
        for asset, entry in sorted(summary["by_asset"].items()):
            lines.append(
                f"{asset:12} {entry['checked']:8d} {entry['agree']:6d} {entry['disagree']:9d}"
            )
    if summary["tp_rows"]:
        lines.append("")
        lines.append(
            f"take-profit exits          : {summary['tp_rows']}"
            f"  (direction right at expiry in {summary['tp_direction_right']},"
            f" wrong in {summary['tp_direction_wrong']})"
        )
        lines.append("what the take-profit exits were worth:")
        lines.append(f"  booked (closed at the target) : {_cents(summary['tp_booked_pnl_cents'])}")
        lines.append(f"  if held to the expiry instead  : {_cents(summary['tp_held_pnl_cents'])}")
        lines.append(f"  the take-profit rule saved      : {_cents(summary['tp_saved_cents'])}")
        lines.append("after the fee (the two are never added together):")
        lines.append(
            f"  booked, with the fee of the exit leg : "
            f"{_cents(summary.get('tp_net_booked_cents_direct', 0))}"
        )
        lines.append(
            f"  held to the expiry, entry leg only   : "
            f"{_cents(summary.get('tp_net_held_cents_direct', 0))}"
        )
    lines.append("")
    lines.append(f"journal total P/L (settled + tp)  : {_cents(summary['journal_total_pnl_cents'])}")
    if summary["pending"]:
        lines.append("")
        lines.append(
            f"not finalized by Kalshi yet     : {summary['pending']}"
            f" ({_cents(summary['pending_pnl_cents'])}) - run the tool again later"
        )
    if summary["errors"]:
        lines.append(f"lookup errors                   : {summary['errors']}")
    lines.append("")
    lines.append("'BOT' is the side the journal says won, 'KALSHI' the official result.")
    lines.append("A MISMATCH means the bot's own price reading disagreed with the")
    lines.append("settlement, so that row's win/loss label (and its P/L) is wrong.")
    if summary.get("sidecar"):
        lines.append("")
        lines.append(f"every number above is a row of the sidecar: {summary['sidecar']}")
    return lines


CAVEATS = [
    "",
    "== Caveats ==",
    "- read-only: one GET per settled contract, no trading endpoint, the",
    "  alert journal is not modified",
    "- a disagreement can be caused by the bot reading a different price",
    "  source than Kalshi settles against; it is not proof of a bad trade",
    "- a take-profit exit was closed before the expiry, so it has no verdict;",
    "  Kalshi's result only shows whether the direction was right in the end",
    "- the fee columns use the official quadratic fee schedule and the balance",
    "  grid of the account; they do not include slippage, and the take profit",
    "  exit is modelled at the target - a fill at that price is not certain",
]


# -------------------------------------------------------------------- cli

def write_csv(path: str | Path, comparisons: Sequence[Dict[str, Any]]) -> None:
    """Write the comparison to a sidecar CSV (the journal stays untouched)."""
    if not comparisons:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fields = list(comparisons[0].keys())
    with target.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for row in comparisons:
            writer.writerow(row)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only reconciliation of the alert journal against Kalshi's official results.")
    parser.add_argument("--logbook", default="logs/alerts.csv",
                        help="path of the CSV alert journal (default: logs/alerts.csv)")
    parser.add_argument("--config", default="config.yaml",
                        help="path of the config file (default: config.yaml)")
    parser.add_argument("--out", default="logs/reconciliation.csv",
                        help="sidecar CSV with the per-trade comparison")
    parser.add_argument("--include-tp", action="store_true",
                        help="also check take-profit exits (they carry no verdict)")
    parser.add_argument("--depth-file", default="logs/depth.csv",
                        help="the depth sidecar of the book (default: logs/depth.csv)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--delay", type=float, default=0.25,
                        help="pause between requests in seconds (default: 0.25)")
    return parser


async def run(args: argparse.Namespace) -> int:
    import aiohttp

    from .config import Config
    from .kalshi import KalshiClient

    rows = read_rows(args.logbook)
    if not rows:
        print(f"No rows in {args.logbook} - nothing to reconcile.")
        return 0

    # Only settled trades carry a verdict.  Take-profit exits are optional
    # extra information (they were closed before the expiry).
    wanted = [r for r in rows if str(r.get("outcome", "")).strip().lower() in ("win", "loss")]
    if args.include_tp:
        wanted += [r for r in rows if str(r.get("outcome", "")).strip().lower() == "tp"]
    if not wanted:
        print("No settled trades in the journal yet - nothing to reconcile.")
        return 0

    tickers: List[str] = []
    for row in wanted:
        ticker = str(row.get("ticker", "") or "").strip()
        if ticker and ticker not in tickers:
            tickers.append(ticker)

    config = Config.load(args.config, settings=None)
    async with aiohttp.ClientSession() as session:
        client = KalshiClient(config.section("kalshi"), session)
        print(f"Reconciling {len(tickers)} contracts against Kalshi (read-only)...")
        markets = await fetch_markets(client, tickers, delay_s=args.delay)

    # The depth of the book (P0-1).  It is optional: without the sidecar the
    # depth columns are empty and nothing else changes.
    depth_index = None
    depth_path = Path(getattr(args, "depth_file", None) or "logs/depth.csv")
    if depth_path.exists():
        from .depth import DepthIndex

        depth_index = DepthIndex.from_file(depth_path)
        print(f"depth samples: {depth_path} ({len(depth_index.rows)} row(s))")
    else:
        print(f"no depth sidecar at {depth_path} - the depth columns stay empty")

    comparisons = [
        compare_row(row, markets.get(str(row.get("ticker", "")), {}), depth_index)
        for row in wanted
    ]
    summary = summarize(comparisons)

    write_csv(args.out, comparisons)
    summary["sidecar"] = str(args.out)

    if args.json:
        print(json.dumps({"summary": summary, "trades": comparisons}, indent=2, default=str))
        return 0

    print()
    for line in format_reconciliation(comparisons):
        print(line)
    for line in format_summary(summary):
        print(line)
    for line in CAVEATS:
        print(line)
    print(f"\nwritten: {args.out}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
