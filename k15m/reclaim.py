"""
Re-adopt the alerts that a previous process left open in the journal.

Every alert the bot fires is written to the journal (``logs/alerts.csv``)
and stays open until its take profit is hit or its contract settles.  Both
happen inside the process that fired the alert, so a restart (or a crash)
in between leaves the row open forever: the new process has no memory of
it, and the row is never settled again.

This module holds the pure part of the repair: read the open rows, rebuild
the alert that was in flight, and map an official Kalshi result onto an
outcome.  The engine does the talking to Kalshi.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from .primitives import parse_ts
from .primitives import read_journal_rows

# Kalshi quotes the 15 minute contracts in US Eastern Time.
ET = ZoneInfo("America/New_York")

# Ticker layout: KX<ASSET>15M-<YY><MON><DD><HH><MM>-<strike>
_TICKER_TIME_RE = re.compile(r"-(\d{2}[A-Z]{3}\d{6})(?:-|$)")

# The outcome values the journal understands.
CLOSED_OUTCOMES = ("tp", "win", "loss")


def ticker_close_time(ticker: str, tz: Any = ET) -> Optional[float]:
    """
    The expiry of a Kalshi 15 minute ticker, as an epoch timestamp.

    ``KXHYPE15M-26DEC121145-45`` closes at 11:45 US/Eastern on 2026-12-12.
    Returns None when the ticker does not carry a timestamp.
    """
    match = _TICKER_TIME_RE.search(str(ticker or ""))
    if not match:
        return None
    try:
        stamp = datetime.strptime(match.group(1), "%y%b%d%H%M")
    except ValueError:
        return None
    try:
        return stamp.replace(tzinfo=tz).timestamp()
    except (OSError, OverflowError, ValueError):
        return None


def _int(value: Any) -> Optional[int]:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _float(value: Any) -> Optional[float]:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def unsettled_rows(path: Any) -> List[Dict[str, str]]:
    """
    The journal rows that were never closed.

    A row is open when it has no outcome yet.  Rows with an outcome (tp,
    win, loss) are done; a row without a ticker cannot be matched back to
    an alert and is skipped.
    """
    rows = read_journal_rows(path, ignore_errors=False)
    out: List[Dict[str, str]] = []
    for row in rows:
        outcome = str(row.get("outcome", "") or "").strip().lower()
        if outcome in CLOSED_OUTCOMES:
            continue
        if not str(row.get("ticker", "") or "").strip():
            continue
        out.append(row)
    return out


def alert_fields(row: Dict[str, str], close_time: Optional[float] = None) -> Dict[str, Any]:
    """
    Rebuild the alert that was in flight when the process died.

    The journal does not carry the close time of the contract, so it is
    taken from the market payload when the caller has one and derived from
    the ticker otherwise.
    """
    ticker = str(row.get("ticker", "") or "")
    asset = str(row.get("asset", "") or "")
    setup = str(row.get("setup", "") or "")
    tp_target = _int(row.get("tp_target_cents", ""))
    if tp_target is not None and tp_target <= 0:
        tp_target = None
    return {
        "key": f"{asset}|{setup}|{ticker}",
        "asset": asset,
        "setup": setup,
        "ticker": ticker,
        "direction": str(row.get("direction", "") or ""),
        "entry_ask": _int(row.get("entry_ask_cents", "")) or 0,
        "max_entry": _int(row.get("max_entry_cents", "")) or 0,
        "tp_cents": _int(row.get("tp_cents", "")) or 0,
        "tp_target": tp_target,
        "target_price": _float(row.get("target_price", "")),
        "close_time": close_time if close_time else ticker_close_time(ticker),
        "alerted_ts": parse_ts(row.get("alert_ts", "")) or 0.0,
        "minutes_left": _float(row.get("minutes_left", "")),
        "notes": str(row.get("notes", "") or ""),
    }


def official_outcome(
    result: str, direction: str, entry_cents: int
) -> Optional[Tuple[str, float]]:
    """
    The outcome of an alert according to the official Kalshi result.

    ``result`` is the market result ("yes" / "no"), ``direction`` the side
    the bot bought ("YES" / "NO") and ``entry_cents`` what it paid.  A
    binary pays 100c, so a win is ``100 - entry`` and a loss is ``-entry``.
    Returns None when the result is not a settled one.
    """
    verdict = str(result or "").strip().lower()
    side = str(direction or "").strip().upper()
    if verdict not in ("yes", "no"):
        return None
    entry = int(entry_cents or 0)
    won = (verdict == "yes") if side == "YES" else (verdict == "no")
    if won:
        return "win", float(100 - entry)
    return "loss", float(-entry)
