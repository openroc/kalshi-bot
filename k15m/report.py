"""
Read-only P/L report over the alert journal (``logs/alerts.csv``).

The journal already holds the full life cycle of every alert, so the report
only has to read it - it never talks to Kalshi, never sends Telegram and
never touches a trading endpoint.  That makes it safe to run *next to* a
live bot: the running process keeps writing the CSV while the report reads
it.

    python -m k15m.main --mode report
    python -m k15m.main --mode report --logbook logs/alerts.csv --limit 20

What the numbers mean
---------------------
``pnl_cents`` is the paper profit of **one contract**, in cents, without
fees and without slippage:

* ``tp``    - the take-profit level was reached.  The profit is
              ``tp_cents`` (i.e. ``tp_target_cents - entry_ask_cents``),
              assuming the position could be closed at the target price.
* ``win``   - the contract settled in our favour at expiry.  A binary pays
              100c, so the profit is ``100 - entry_ask_cents``.
* ``loss``  - the contract settled against us.  The loss is
              ``-entry_ask_cents`` (the entry price is gone).
* ``unknown`` - no settlement price was available, so nothing is booked.
* empty     - the alert is still open (no outcome yet).

The win/loss verdict is usually the bot's *own* reading of the underlying
price at the close, not Kalshi's official settlement.  On the crypto series
Kalshi settles against the CF Benchmarks 60s average while the bot watches a
spot price (the Kraken last trade with the ``alt`` driver), so a thin row can
disagree with the real result.

Rows that were booked from Kalshi's own finalized result say so in their
``notes``.  The report keeps the two kinds of win/loss row apart and says
where each one comes from.  A ``tp`` row is the bot's own exit at the
take-profit price - it is not a settlement at all.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .logbook import (
    OFFICIAL_SETTLEMENT_MARKERS,
    SETTLEMENT_SOURCE_BOT,
    SETTLEMENT_SOURCE_OFFICIAL,
    SETTLEMENT_SOURCE_TP_EXIT,
    parse_settlement_source,
)

# ---------------------------------------------------------------- reading

#: Column that carries the source journal of a row (added when several
#: journals are read at once, e.g. an archive next to the live journal).
SOURCE_KEY = "_journal"


def read_rows(path: str | Path) -> List[Dict[str, str]]:
    """
    Read the journal.

    The file is opened, read and closed in one go, so the window in which the
    bot cannot replace the journal is as short as possible.  A missing or
    unreadable file is not an error - the report simply has nothing to show.
    """
    file_path = Path(path)
    if not file_path.exists():
        return []
    try:
        with file_path.open("r", newline="", encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh))
    except OSError:
        return []
    return [dict(row) for row in rows]


def read_journals(paths: Sequence[str | Path]) -> List[Dict[str, str]]:
    """
    Read several journals at once and merge them by alert time.

    Used to show an archived era and the live journal side by side; every
    row remembers which file it came from (``_journal``).
    """
    merged: List[Dict[str, str]] = []
    for path in paths:
        label = Path(path).name
        for row in read_rows(path):
            row[SOURCE_KEY] = label
            merged.append(row)
    merged.sort(key=lambda row: str(row.get("alert_ts", "")))
    return merged


def parse_ts(value: Any) -> Optional[float]:
    """Epoch seconds or an ISO timestamp -> epoch seconds."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    from datetime import datetime

    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
        except (OSError, OverflowError):
            # Windows cannot turn pre-1970 dates into a timestamp.
            return None
    return None


def filter_rows(
    rows: List[Dict[str, str]],
    since: Optional[str] = None,
    until: Optional[str] = None,
) -> List[Dict[str, str]]:
    """Keep the alerts of a time window (both ends inclusive)."""
    start = parse_ts(since) if since else None
    end = parse_ts(until) if until else None
    if start is None and end is None:
        return rows
    kept: List[Dict[str, str]] = []
    for row in rows:
        ts = parse_ts(row.get("alert_ts"))
        if ts is None:
            ts = parse_ts(row.get("alert_ts_iso"))
        if ts is None:
            continue
        if start is not None and ts < start:
            continue
        if end is not None and ts > end:
            continue
        kept.append(row)
    return kept


def _to_float(value: Any) -> Optional[float]:
    try:
        text = str(value).strip()
        if not text:
            return None
        return float(text)
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> Optional[int]:
    number = _to_float(value)
    return int(number) if number is not None else None


def outcome_of(row: Dict[str, str]) -> str:
    """The outcome bucket of a journal row."""
    raw = str(row.get("outcome", "") or "").strip().lower()
    if raw in ("tp", "win", "loss"):
        return raw
    if raw == "unknown":
        return "unknown"
    return "open"


def _is_closed(outcome: str) -> bool:
    """Closed = the position has a booked profit or loss."""
    return outcome in ("tp", "win", "loss")


def settlement_source(row: Dict[str, str]) -> str:
    """
    Where the outcome of a journal row comes from.

    * ``official`` - booked from Kalshi's own finalized result (the row says
      so in its notes).
    * ``bot``     - booked from the bot's own reading of the price at the
      close.
    * ``tp_exit`` - the take profit was reached; the bot's own exit, not a
      settlement.  A row can carry an official note *and* be a tp - the exit
      happened first, so it stays an exit.
    * ``none``    - the row is still open or was booked as ``unknown``.

    Since 2026-12-19 a row carries its source as a ``src=`` token in the
    notes (P1-3).  That token is authoritative for a closed row; a row that
    was written before it (no token) is read the way it always was, from the
    outcome and the old note markers.
    """
    outcome = outcome_of(row)
    if outcome == "tp":
        return "tp_exit"
    notes = str(row.get("notes", "") or "")
    marked = parse_settlement_source(notes)
    if marked and outcome in ("win", "loss"):
        if marked == SETTLEMENT_SOURCE_OFFICIAL:
            return SETTLEMENT_SOURCE_OFFICIAL
        if marked == SETTLEMENT_SOURCE_BOT:
            return SETTLEMENT_SOURCE_BOT
        if marked == SETTLEMENT_SOURCE_TP_EXIT:
            return SETTLEMENT_SOURCE_TP_EXIT
    if any(marker in notes for marker in OFFICIAL_SETTLEMENT_MARKERS):
        return "official"
    if outcome in ("win", "loss"):
        return "bot"
    return "none"


# ---------------------------------------------------------------- summary

def summarize(rows: List[Dict[str, str]]) -> Dict[str, Any]:
    """Aggregate the journal into counts, totals and per-group subtotals."""
    counts = {"tp": 0, "win": 0, "loss": 0, "unknown": 0, "open": 0}
    pnl_total = 0.0
    booked = 0
    wins: List[float] = []
    losses: List[float] = []
    by_setup: Dict[str, Dict[str, Any]] = {}
    by_asset: Dict[str, Dict[str, Any]] = {}
    by_direction: Dict[str, Dict[str, Any]] = {}
    by_journal: Dict[str, Dict[str, Any]] = {}
    # Only the win/loss rows are counted here - a tp row is an exit, not a
    # settlement, and an open row has no verdict at all.
    by_source: Dict[str, Dict[str, Any]] = {
        "official": {"rows": 0, "wins": 0, "losses": 0, "pnl_cents": 0.0},
        "bot": {"rows": 0, "wins": 0, "losses": 0, "pnl_cents": 0.0},
    }

    for row in rows:
        outcome = outcome_of(row)
        counts[outcome] = counts.get(outcome, 0) + 1
        pnl = _to_float(row.get("pnl_cents"))
        closed = _is_closed(outcome)
        if closed and pnl is not None:
            booked += 1
            pnl_total += pnl
            (wins if pnl > 0 else losses).append(pnl)

        setup = str(row.get("setup", "") or "?")
        asset = str(row.get("asset", "") or "?")
        direction = str(row.get("direction", "") or "?")

        for bucket, key in ((by_setup, setup), (by_asset, asset), (by_direction, direction)):
            entry = bucket.setdefault(key, {"alerts": 0, "closed": 0, "pnl_cents": 0.0})
            entry["alerts"] += 1
            if closed and pnl is not None:
                entry["closed"] += 1
                entry["pnl_cents"] += pnl

        # Win/loss rows only: where did the verdict come from - Kalshi's
        # official settlement or the bot's own reading of the price?
        if outcome in ("win", "loss") and pnl is not None:
            source = settlement_source(row)
            entry = by_source.setdefault(
                source, {"rows": 0, "wins": 0, "losses": 0, "pnl_cents": 0.0})
            entry["rows"] += 1
            entry["wins" if outcome == "win" else "losses"] += 1
            entry["pnl_cents"] += pnl

        # Only when more than one journal was read (e.g. an archive next to
        # the live journal) - that is what makes the eras visible.
        journal = str(row.get(SOURCE_KEY, "") or "")
        if journal:
            entry = by_journal.setdefault(journal, {"alerts": 0, "closed": 0, "pnl_cents": 0.0})
            entry["alerts"] += 1
            if closed and pnl is not None:
                entry["closed"] += 1
                entry["pnl_cents"] += pnl

    def _avg(values: List[float]) -> Optional[float]:
        return sum(values) / len(values) if values else None

    closed_count = counts["tp"] + counts["win"] + counts["loss"]
    return {
        "alerts": len(rows),
        "counts": counts,
        "closed": closed_count,
        "booked": booked,
        "open": counts["open"],
        "pnl_cents": pnl_total,
        "win_rate": (counts["tp"] + counts["win"]) / closed_count if closed_count else None,
        "avg_win_cents": _avg(wins),
        "avg_loss_cents": _avg(losses),
        "by_setup": by_setup,
        "by_asset": by_asset,
        "by_direction": by_direction,
        "by_journal": by_journal if len(by_journal) > 1 else {},
        "by_source": by_source,
    }


# ---------------------------------------------------------------- printing

def _cents(value: Optional[float], signed: bool = True) -> str:
    if value is None:
        return "-"
    if signed:
        return f"{value:+.0f}c"
    return f"{value:.0f}c"


def format_detail(rows: List[Dict[str, str]], limit: Optional[int] = None) -> List[str]:
    """One line per alert, oldest first."""
    shown = rows[-limit:] if limit else rows
    # The source column only shows up when more than one journal was read -
    # that is the case where an archived era and the live journal are mixed.
    sources = {str(row.get(SOURCE_KEY, "") or "") for row in shown}
    show_source = len(sources) > 1
    header = f"{'TIME':19} {'ASSET/SETUP':16} {'DIR':3} {'ENTRY':>5} {'TP':>5} " \
             f"{'OUTCOME':8} {'PNL':>7}"
    if show_source:
        header += f"  {'JOURNAL':28}"
    header += "  TICKER"
    lines = [header]
    for row in shown:
        outcome = outcome_of(row)
        pnl = _to_float(row.get("pnl_cents")) if _is_closed(outcome) else None
        line = (
            f"{str(row.get('alert_ts_iso', ''))[:19]:19} "
            f"{str(row.get('asset', '?')) + '/' + str(row.get('setup', '?')):16} "
            f"{str(row.get('direction', '?')):3} "
            f"{_cents(_to_float(row.get('entry_ask_cents')), signed=False):>5} "
            f"{_cents(_to_float(row.get('tp_target_cents')), signed=False):>5} "
            f"{outcome:8} "
            f"{_cents(pnl):>7}"
        )
        if show_source:
            line += f"  {str(row.get(SOURCE_KEY, '') or ''):28}"
        line += f"  {str(row.get('ticker', ''))}"
        lines.append(line)
    return lines


def format_summary(summary: Dict[str, Any]) -> List[str]:
    counts = summary["counts"]
    lines = [
        "",
        "== Summary (paper P/L, 1 contract, no fees) ==",
        f"alerts            : {summary['alerts']}",
        f"closed / open     : {summary['closed']} / {summary['open']}",
        f"tp / win / loss   : {counts['tp']} / {counts['win']} / {counts['loss']}"
        f"   (unknown {counts['unknown']})",
        f"total P/L         : {_cents(summary['pnl_cents'])}",
    ]
    win_rate = summary["win_rate"]
    if win_rate is not None:
        lines.append(f"hit rate          : {win_rate * 100:.1f}%  (tp + win / closed)")
    if summary["avg_win_cents"] is not None:
        lines.append(f"avg win / loss    : {_cents(summary['avg_win_cents'])}"
                     f" / {_cents(summary['avg_loss_cents'])}")
    else:
        lines.append("avg win / loss    : - / -")

    def _group(title: str, bucket: Dict[str, Dict[str, Any]]) -> None:
        if not bucket:
            return
        lines.append("")
        lines.append(f"== By {title} ==")
        lines.append(f"{title.upper():16} {'ALERTS':>6} {'CLOSED':>6} {'P/L':>8}")
        for key, entry in sorted(bucket.items(), key=lambda kv: (-kv[1]["alerts"], kv[0])):
            lines.append(
                f"{key:16} {entry['alerts']:6d} {entry['closed']:6d} {_cents(entry['pnl_cents']):>8}"
            )

    _group("setup", summary["by_setup"])
    _group("asset", summary["by_asset"])
    _group("direction", summary["by_direction"])
    _group("journal", summary.get("by_journal") or {})

    by_source = summary.get("by_source") or {}
    if any((entry or {}).get("rows") for entry in by_source.values()):
        lines.append("")
        lines.append("== By settlement source (win/loss rows) ==")
        lines.append(f"{'SOURCE':16} {'ROWS':>6} {'WINS':>6} {'LOSSES':>7} {'P/L':>8}")
        for key in ("official", "bot"):
            entry = by_source.get(key) or {}
            lines.append(
                f"{key:16} {entry.get('rows', 0):6d} {entry.get('wins', 0):6d}"
                f" {entry.get('losses', 0):7d} {_cents(entry.get('pnl_cents', 0.0)):>8}"
            )
    return lines


def format_caveats(summary: Dict[str, Any]) -> List[str]:
    """
    The caveat block.

    As long as no row was booked from Kalshi's official result the old
    wording is kept: everything the bot settles itself is its own reading of
    the price.  Once official rows are in the journal the win/loss rows are
    explained line by line, because they no longer all come from the same
    place.
    """
    lines = [
        "",
        "== Caveats ==",
        "- paper P/L: one contract per alert, no fees, no slippage",
        "- 'tp' assumes the position could be closed at the take-profit price",
    ]
    by_source = summary.get("by_source") or {}
    official = by_source.get("official") or {}
    bot = by_source.get("bot") or {}
    official_rows = int(official.get("rows", 0) or 0)
    bot_rows = int(bot.get("rows", 0) or 0)
    if official_rows:
        lines.append("- the win/loss rows come from two different places:")
        lines.append(
            f"  - Kalshi official settlement ({official_rows} rows): booked from"
            " Kalshi's own finalized result"
        )
        lines.append(
            f"  - the bot's own price reading at the close ({bot_rows} rows):"
            " crypto settles on the CF Benchmarks"
        )
        lines.append(
            "    60s average, the bot watches a spot price (Kraken last trade)"
            " - thin rows can differ"
        )
        lines.append(
            "- 'tp' is the bot's own exit at the take-profit price, not a settlement"
        )
    else:
        lines.append("- win/loss is the bot's own reading of the price at the close, not")
        lines.append("  Kalshi's official settlement (crypto settles on the CF Benchmarks")
        lines.append("  60s average, the bot watches a spot price (Kraken last trade)"
                     " - thin rows can differ)")
    return lines


def build_report(
    rows: List[Dict[str, str]],
    limit: Optional[int] = None,
    with_caveats: bool = True,
) -> str:
    """The whole report as one text block."""
    if not rows:
        return "No alerts in the journal yet."
    lines = format_detail(rows, limit=limit)
    summary = summarize(rows)
    lines += format_summary(summary)
    if with_caveats:
        lines += format_caveats(summary)
    return "\n".join(lines)


def build_telegram_report(rows: List[Dict[str, str]], detail: int = 12) -> str:
    """
    A short P/L report for Telegram (HTML).

    ``rows`` may come in any order - the summary is order independent and the
    detail table is sorted by alert time, oldest first.
    """
    import html as _html

    if not rows:
        return "No alerts in the journal yet."
    ordered = sorted(rows, key=lambda row: str(row.get("alert_ts", "")))
    summary = summarize(rows)
    counts = summary["counts"]

    lines = [
        "<b>P/L report</b> (paper, 1 contract, no fees)",
        f"alerts {summary['alerts']} | closed {summary['closed']} | open {summary['open']}",
        f"tp {counts['tp']} / win {counts['win']} / loss {counts['loss']}"
        + (f" / unknown {counts['unknown']}" if counts["unknown"] else ""),
        f"total P/L: <b>{_cents(summary['pnl_cents'])}</b>",
    ]
    win_rate = summary["win_rate"]
    if win_rate is not None:
        lines.append(f"hit rate: {win_rate * 100:.1f}%")

    if summary["by_setup"]:
        lines.append("")
        lines.append("by setup:")
        for key, entry in sorted(summary["by_setup"].items(), key=lambda kv: (-kv[1]["alerts"], kv[0])):
            lines.append(f"  {key}: {entry['alerts']} alerts, {_cents(entry['pnl_cents'])}")

    lines.append("")
    lines.append(f"last {min(detail, len(ordered))} alerts:")
    for row in ordered[-detail:]:
        outcome = outcome_of(row)
        pnl = _to_float(row.get("pnl_cents")) if _is_closed(outcome) else None
        stamp = _html.escape(str(row.get("alert_ts_iso", ""))[:16])
        asset = _html.escape(str(row.get("asset", "?")))
        setup = _html.escape(str(row.get("setup", "?")))
        direction = _html.escape(str(row.get("direction", "?")))
        entry = _html.escape(str(row.get("entry_ask_cents", "")))
        lines.append(f"  {stamp} {asset}/{setup} {direction} {entry}c -> {outcome} {_cents(pnl)}")

    by_source = summary.get("by_source") or {}
    official_rows = int((by_source.get("official") or {}).get("rows", 0) or 0)
    bot_rows = int((by_source.get("bot") or {}).get("rows", 0) or 0)

    lines.append("")
    if official_rows:
        lines.append(
            f"<i>Paper P/L, no fees. win/loss rows: {official_rows} from Kalshi's"
            f" official settlement, {bot_rows} from the bot's own price reading"
            " (not the official settlement). 'tp' is the bot's own exit, not a"
            " settlement.</i>"
        )
    else:
        lines.append("<i>Paper P/L, no fees. win/loss is the bot's own price reading, "
                     "not Kalshi's official settlement.</i>")
    return "\n".join(lines)


def build_json(rows: List[Dict[str, str]], limit: Optional[int] = None) -> str:
    """Machine readable variant: the detail rows plus the summary."""
    shown = rows[-limit:] if limit else rows
    payload = {
        "summary": summarize(rows),
        "alerts": [
            {
                "time": row.get("alert_ts_iso", ""),
                "asset": row.get("asset", ""),
                "setup": row.get("setup", ""),
                "ticker": row.get("ticker", ""),
                "direction": row.get("direction", ""),
                "entry_ask_cents": _to_float(row.get("entry_ask_cents")),
                "tp_target_cents": _to_float(row.get("tp_target_cents")),
                "outcome": outcome_of(row),
                "source": settlement_source(row),
                "pnl_cents": _to_float(row.get("pnl_cents")) if _is_closed(outcome_of(row)) else None,
            }
            for row in shown
        ],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False, default=str)


# -------------------------------------------------------------------- cli

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only P/L report over the alert journal (no network, no trading).")
    parser.add_argument("logbook", nargs="?", default="logs/alerts.csv",
                        help="path of the CSV alert journal (default: logs/alerts.csv). "
                             "Several journals: 'a.csv,b.csv' - they are merged by "
                             "alert time and the source is shown per row.")
    parser.add_argument("--limit", type=int, default=None,
                        help="only show the last N alerts in the detail table")
    parser.add_argument("--since", default=None,
                        help="only alerts at or after this timestamp (ISO or epoch)")
    parser.add_argument("--until", default=None,
                        help="only alerts at or before this timestamp (ISO or epoch)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--no-caveats", action="store_true", help="omit the caveat block")
    args = parser.parse_args(argv)

    paths = [part.strip() for part in str(args.logbook).split(",") if part.strip()]
    rows = read_journals(paths or ["logs/alerts.csv"])
    rows = filter_rows(rows, since=args.since, until=args.until)
    if args.json:
        print(build_json(rows, limit=args.limit))
    else:
        print(build_report(rows, limit=args.limit, with_caveats=not args.no_caveats))
    return 0


if __name__ == "__main__":
    sys.exit(main())
