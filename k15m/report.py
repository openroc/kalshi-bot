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

The win/loss verdict is the bot's *own* reading of the underlying price at
the close, not Kalshi's official settlement.  On the crypto series Kalshi
settles against the CF Benchmarks 60s average while the bot watches the
Pyth spot, so a thin row can disagree with the real result.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------- reading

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
    lines = [
        f"{'TIME':19} {'ASSET/SETUP':16} {'DIR':3} {'ENTRY':>5} {'TP':>5} "
        f"{'OUTCOME':8} {'PNL':>7}  TICKER",
    ]
    for row in shown:
        outcome = outcome_of(row)
        pnl = _to_float(row.get("pnl_cents")) if _is_closed(outcome) else None
        lines.append(
            f"{str(row.get('alert_ts_iso', ''))[:19]:19} "
            f"{str(row.get('asset', '?')) + '/' + str(row.get('setup', '?')):16} "
            f"{str(row.get('direction', '?')):3} "
            f"{_cents(_to_float(row.get('entry_ask_cents')), signed=False):>5} "
            f"{_cents(_to_float(row.get('tp_target_cents')), signed=False):>5} "
            f"{outcome:8} "
            f"{_cents(pnl):>7}  "
            f"{str(row.get('ticker', ''))}"
        )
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
    return lines


CAVEATS = [
    "",
    "== Caveats ==",
    "- paper P/L: one contract per alert, no fees, no slippage",
    "- 'tp' assumes the position could be closed at the take-profit price",
    "- win/loss is the bot's own reading of the price at the close, not",
    "  Kalshi's official settlement (crypto settles on the CF Benchmarks",
    "  60s average, the bot watches the Pyth spot - thin rows can differ)",
]


def build_report(
    rows: List[Dict[str, str]],
    limit: Optional[int] = None,
    with_caveats: bool = True,
) -> str:
    """The whole report as one text block."""
    if not rows:
        return "No alerts in the journal yet."
    lines = format_detail(rows, limit=limit)
    lines += format_summary(summarize(rows))
    if with_caveats:
        lines += CAVEATS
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

    lines.append("")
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
                        help="path of the CSV alert journal (default: logs/alerts.csv)")
    parser.add_argument("--limit", type=int, default=None,
                        help="only show the last N alerts in the detail table")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--no-caveats", action="store_true", help="omit the caveat block")
    args = parser.parse_args(argv)

    rows = read_rows(args.logbook)
    if args.json:
        print(build_json(rows, limit=args.limit))
    else:
        print(build_report(rows, limit=args.limit, with_caveats=not args.no_caveats))
    return 0


if __name__ == "__main__":
    sys.exit(main())
