"""
Layer 3 - the measurement layer.

Every threshold change of this bot is only worth as much as the sample it was
picked from.  This module reads the alert journal(s) and reports, per setup:

  * how many alerts there were and how many of them are closed,
  * the win rate, the average win and the average loss,
  * the breakeven win rate - the win rate a setup needs to break even,
  * the expected value per closed alert,
  * the distribution of the entry prices,
  * how many different trading days the sample covers,

and - the point of the whole module - it states whether the sample is big
enough to draw a conclusion from:

    at least ``MIN_ALERTS`` closed alerts AND at least ``MIN_DAYS`` trading
    days.

Below that line the numbers are still printed, but they are marked as noise
and must not be used to move a threshold.

The module is read only: it never talks to Kalshi, never sends Telegram and
never touches a trading endpoint.

    python scripts/setup_stats.py logs/alerts.csv
    python scripts/setup_stats.py logs/alerts.csv logs/archive/*.csv --json

Two machines that run the same bot produce the same alerts, so their journals
must not be added up.  The rows are therefore deduplicated by
``(ticker, setup, direction)`` - one contract, one setup and one side is one
signal, however many bots saw it.  ``--reference`` names the journal that
wins when the same alert shows up twice.

The numbers above are gross: one contract per alert, no fee, no slippage.
The official Kalshi fee is not small compared to what the setups make, so it
has to be in the measurement.  The fee-aware block is therefore opt in::

    python scripts/setup_stats.py logs/alerts.csv --fees

It is appended at the end of the report; the plain report stays byte for byte
what it was, so the two machines can still be compared against each other and
against an older run.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .fees import MODELS, format_cents, format_pct, summarize
from .primitives import parse_ts
from .report import (
    SOURCE_KEY,
    filter_rows,
    outcome_of,
    read_journals,
    settlement_source,
)

#: A setup needs this many closed alerts before its numbers mean something.
MIN_ALERTS = 30

#: ...and they have to come from at least this many trading days.
MIN_DAYS = 3

_CLOSED = ("tp", "win", "loss")


# ------------------------------------------------------------------ helpers
def wilson_interval(
    successes: int, trials: int, z: float = 1.96
) -> Tuple[Optional[float], Optional[float]]:
    """
    The 95% interval of a hit rate.

    A win rate without an interval is a number that could have been almost
    anything: with 86 alerts a 70% hit rate is compatible with everything
    between roughly 59% and 79%.  The interval is what says how much the
    number is worth - and it is the reason the sample gate exists.
    """
    if not trials:
        return (None, None)
    p = successes / trials
    denominator = 1 + z * z / trials
    centre = (p + z * z / (2 * trials)) / denominator
    half = z * math.sqrt(p * (1 - p) / trials + z * z / (4 * trials * trials))
    half /= denominator
    return (max(0.0, centre - half), min(1.0, centre + half))


def drawdown_and_streak(
    series: Sequence[Tuple[float, float]]
) -> Tuple[float, int]:
    """
    The largest drop of the cumulative P/L and the longest losing streak.

    ``series`` holds ``(timestamp, pnl)`` pairs of the closed alerts.
    """
    cumulative = 0.0
    peak = 0.0
    max_drawdown = 0.0
    streak = 0
    longest_streak = 0
    for _ts, pnl in sorted(series, key=lambda item: item[0]):
        cumulative += pnl
        peak = max(peak, cumulative)
        max_drawdown = max(max_drawdown, peak - cumulative)
        if pnl < 0:
            streak += 1
            longest_streak = max(longest_streak, streak)
        else:
            streak = 0
    return (max_drawdown, longest_streak)


def _entry_bucket(row: Dict[str, str]) -> str:
    """The entry price in a coarse bucket - the price is what is risked."""
    entry = _to_float(row.get("entry_ask_cents"))
    if entry is None:
        return "?"
    if entry < 10:
        return "00-09c"
    if entry < 20:
        return "10-19c"
    if entry < 30:
        return "20-29c"
    return "30c+"


def row_key(row: Dict[str, str]) -> Tuple[str, str, str]:
    """
    The identity of an alert: the contract, the setup and the side.

    The entry price is not part of it: two bots that see the same signal a
    second apart quote slightly different prices, and they are still the same
    alert.  A contract lives 15 minutes and the bot never alerts the same
    setup on the same contract twice, so one key is one signal.
    """
    return (
        str(row.get("ticker", "") or ""),
        str(row.get("setup", "") or ""),
        str(row.get("direction", "") or ""),
    )


def _ts_of(row: Dict[str, str]) -> float:
    ts = parse_ts(row.get("alert_ts"))
    if ts is None:
        ts = parse_ts(row.get("alert_ts_iso"))
    return ts if ts is not None else 0.0


def _rank(row: Dict[str, str]) -> int:
    """How much a row is worth when the same alert shows up twice."""
    outcome = outcome_of(row)
    if outcome in _CLOSED:
        return 2
    if outcome == "open":
        return 1
    return 0


def dedupe(
    rows: List[Dict[str, str]], reference: Optional[str] = None
) -> Tuple[List[Dict[str, str]], int]:
    """
    Drop the duplicated alerts.

    The same signal seen by two bots (or by two processes) shows up twice in
    the merged journals.  Such a row is one alert, not two, so the rows are
    keyed by ``(ticker, setup, direction)``.

    When the same alert is in two journals, the row of the reference journal
    wins; without a reference the closed row wins (it carries the result),
    and the earliest row breaks the tie.
    """
    best: Dict[Tuple[str, str, str], Dict[str, str]] = {}
    order: Dict[Tuple[str, str, str], int] = {}
    for index, row in enumerate(rows):
        key = row_key(row)
        if not key[0]:
            continue
        current = best.get(key)
        if current is None:
            best[key] = row
            order[key] = index
            continue
        current_score = (
            str(current.get(SOURCE_KEY, "") or "") == reference,
            _rank(current),
            -order[key],
        )
        row_score = (
            str(row.get(SOURCE_KEY, "") or "") == reference,
            _rank(row),
            -index,
        )
        if row_score > current_score:
            best[key] = row
            order[key] = index
    kept = sorted(best.values(), key=_ts_of)
    return kept, len(rows) - len(kept)


def _to_float(value: Any) -> Optional[float]:
    try:
        text = str(value or "").strip()
        if not text:
            return None
        return float(text)
    except (TypeError, ValueError):
        return None


def _day_of(row: Dict[str, str]) -> Optional[str]:
    ts = parse_ts(row.get("alert_ts"))
    if ts is None:
        ts = parse_ts(row.get("alert_ts_iso"))
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


# ------------------------------------------------------------------ stats
def group_stats(rows: List[Dict[str, str]]) -> Dict[str, Any]:
    """The numbers of one group of alerts (one setup, one asset, ...)."""
    wins: List[float] = []
    losses: List[float] = []
    entries: List[float] = []
    days: set = set()
    pnl_total = 0.0
    closed = 0
    counts = {"tp": 0, "win": 0, "loss": 0, "unknown": 0, "open": 0}
    capital = 0.0
    gross_profit = 0.0
    gross_loss = 0.0
    expiry_wins = 0
    expiry_win_pnl = 0.0
    series: List[Tuple[float, float]] = []

    for row in rows:
        outcome = outcome_of(row)
        counts[outcome] = counts.get(outcome, 0) + 1
        pnl = _to_float(row.get("pnl_cents"))
        if outcome in _CLOSED and pnl is not None:
            closed += 1
            pnl_total += pnl
            if pnl > 0:
                wins.append(abs(pnl))
                gross_profit += abs(pnl)
                if outcome == "win":
                    # An alert that expired in the money: it pays the whole
                    # stake, not the take profit, so it is the big one.
                    expiry_wins += 1
                    expiry_win_pnl += abs(pnl)
            else:
                losses.append(abs(pnl))
                gross_loss += abs(pnl)
            series.append((_ts_of(row), pnl))
        entry = _to_float(row.get("entry_ask_cents"))
        if entry is not None:
            entries.append(entry)
            capital += entry
        day = _day_of(row)
        if day:
            days.add(day)

    avg_win = statistics.fmean(wins) if wins else None
    avg_loss = statistics.fmean(losses) if losses else None
    # The win rate that makes the setup break even: the average loss has to
    # be paid by the average win, so h = avg_loss / (avg_win + avg_loss).
    breakeven = None
    if avg_win and avg_loss and (avg_win + avg_loss) > 0:
        breakeven = avg_loss / (avg_win + avg_loss)
    # The payoff: how much a win is worth against how much a loss costs.
    payoff_ratio = (avg_win / avg_loss) if (avg_win and avg_loss) else None
    # The profit factor: how many cents are made per cent that is lost.
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else None
    # The money: one contract per alert, paid at the entry price.
    roi_on_turnover = (pnl_total / capital) if capital else None
    ci_low, ci_high = wilson_interval(counts["tp"] + counts["win"], closed)
    max_drawdown, longest_streak = drawdown_and_streak(series)

    return {
        "alerts": len(rows),
        "closed": closed,
        "open": counts["open"],
        "unknown": counts["unknown"],
        "wins": counts["tp"] + counts["win"],
        "losses": counts["loss"],
        "win_rate": ((counts["tp"] + counts["win"]) / closed) if closed else None,
        "win_rate_ci_low": ci_low,
        "win_rate_ci_high": ci_high,
        "avg_win_cents": avg_win,
        "avg_loss_cents": avg_loss,
        "payoff_ratio": payoff_ratio,
        "breakeven_win_rate": breakeven,
        "gross_profit_cents": gross_profit,
        "gross_loss_cents": gross_loss,
        "profit_factor": profit_factor,
        "capital_cents": capital,
        "roi_on_turnover": roi_on_turnover,
        "expiry_wins": expiry_wins,
        "expiry_win_pnl_cents": expiry_win_pnl,
        "max_drawdown_cents": max_drawdown,
        "longest_loss_streak": longest_streak,
        "pnl_cents": pnl_total,
        "ev_cents": (pnl_total / closed) if closed else None,
        "entry_min": min(entries) if entries else None,
        "entry_median": statistics.median(entries) if entries else None,
        "entry_max": max(entries) if entries else None,
        "days": sorted(days),
        "day_count": len(days),
    }


def _group(rows: List[Dict[str, str]], key) -> Dict[str, Dict[str, Any]]:
    buckets: Dict[str, List[Dict[str, str]]] = {}
    for row in rows:
        buckets.setdefault(key(row), []).append(row)
    return {name: group_stats(bucket) for name, bucket in buckets.items()}


def setup_stats(
    rows: List[Dict[str, str]],
    min_alerts: int = MIN_ALERTS,
    min_days: int = MIN_DAYS,
) -> Dict[str, Any]:
    """
    The whole measurement of one journal (or of several merged ones).

    ``sufficient`` says whether the sample of a setup may be used to move a
    threshold: it needs ``min_alerts`` closed alerts over ``min_days``
    trading days.
    """
    by_setup = _group(rows, lambda row: str(row.get("setup", "") or "?"))
    by_setup_direction = _group(
        rows,
        lambda row: f"{row.get('setup', '?')}/{row.get('direction', '?')}",
    )
    by_asset = _group(rows, lambda row: str(row.get("asset", "") or "?"))
    by_direction = _group(rows, lambda row: str(row.get("direction", "") or "?"))
    by_entry_bucket = _group(rows, _entry_bucket)

    for name, stats in by_setup.items():
        stats["sufficient"] = (
            stats["closed"] >= min_alerts and stats["day_count"] >= min_days
        )
        stats["min_alerts"] = min_alerts
        stats["min_days"] = min_days

    # The same sample without the alerts that expired in the money: they pay
    # the whole stake, so a few of them can carry a whole run.  Without them
    # the take profit exits are left, and that is the number that says how
    # much of the result depends on a handful of big wins.
    without_expiry_wins = group_stats(
        [row for row in rows if outcome_of(row) != "win"]
    )

    # Where the verdicts come from: an official settlement or the price the
    # bot read itself at the close.  A run whose win/loss rows were all
    # booked by the bot is a run whose verdict rests on the bot's own reading.
    by_settlement_source: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        source = settlement_source(row)
        outcome = outcome_of(row)
        bucket = by_settlement_source.setdefault(
            source, {"rows": 0, "wins": 0, "losses": 0, "pnl_cents": 0.0}
        )
        if outcome in ("win", "loss"):
            bucket["rows"] += 1
            bucket["wins" if outcome == "win" else "losses"] += 1
            pnl = _to_float(row.get("pnl_cents"))
            if pnl is not None:
                bucket["pnl_cents"] += pnl

    return {
        "alerts": len(rows),
        "days": sorted({day for stats in by_setup.values() for day in stats["days"]}),
        "overall": group_stats(rows),
        "by_setup": by_setup,
        "by_setup_direction": by_setup_direction,
        "by_asset": by_asset,
        "by_direction": by_direction,
        "by_entry_bucket": by_entry_bucket,
        "without_expiry_wins": without_expiry_wins,
        "by_settlement_source": by_settlement_source,
        "min_alerts": min_alerts,
        "min_days": min_days,
    }


# --------------------------------------------------------------- printing
def _pct(value: Optional[float]) -> str:
    return "-" if value is None else f"{value * 100:.1f}%"


def _c(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:+.1f}c"


def _plain(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.0f}c"


def _num(value: Optional[float]) -> str:
    """A ratio - the payoff or the profit factor."""
    return "-" if value is None else f"{value:.2f}"


def format_stats(stats: Dict[str, Any], title: str = "per setup") -> List[str]:
    """The measurement as a text block."""
    lines: List[str] = []
    lines.append(f"Setup statistics ({title})")
    lines.append("=" * 72)
    if not stats["alerts"]:
        lines.append("no alerts in the journal(s)")
        return lines
    lines.append(
        f"{stats['alerts']} alert(s) over {len(stats['days'])} trading day(s)"
    )
    lines.append("")

    overall = stats["overall"]
    ci = "-"
    if overall["win_rate_ci_low"] is not None:
        ci = f"{_pct(overall['win_rate_ci_low'])}-{_pct(overall['win_rate_ci_high'])}"
    avg_loss_text = (
        "-" if overall["avg_loss_cents"] is None
        else f"-{overall['avg_loss_cents']:.1f}c"
    )
    lines.append(
        f"win rate {_pct(overall['win_rate'])} (95% CI {ci})   "
        f"avg win {_c(overall['avg_win_cents'])} / avg loss {avg_loss_text}"
    )
    lines.append(
        f"payoff {_num(overall['payoff_ratio'])}   "
        f"profit factor {_num(overall['profit_factor'])}   "
        f"breakeven win rate {_pct(overall['breakeven_win_rate'])}"
    )
    lines.append(
        f"capital {overall['capital_cents']:.0f}c (one contract per alert)   "
        f"P/L {_c(overall['pnl_cents'])}   "
        f"ROI on turnover {_pct(overall['roi_on_turnover'])}   "
        f"EV {_c(overall['ev_cents'])}"
    )
    lines.append(
        f"max drawdown {overall['max_drawdown_cents']:.0f}c   "
        f"longest losing streak {overall['longest_loss_streak']}   "
        f"alerts that expired in the money: {overall['expiry_wins']} "
        f"({_c(overall['expiry_win_pnl_cents'])})"
    )
    lines.append("")

    header = (
        f"{'SETUP':16} {'n':>4} {'closed':>6} {'win%':>6} {'breakeven':>9} "
        f"{'P/L':>8} {'EV':>7} {'entry':>12} {'days':>4}  VERDICT"
    )
    lines.append(header)
    lines.append("-" * len(header))
    for name in sorted(stats["by_setup"]):
        s = stats["by_setup"][name]
        entry = (
            f"{_plain(s['entry_min'])}-{_plain(s['entry_max'])}"
            if s["entry_min"] is not None
            else "-"
        )
        verdict = "sample ok" if s["sufficient"] else "too small - do not tune"
        lines.append(
            f"{name:16} {s['alerts']:4} {s['closed']:6} {_pct(s['win_rate']):>6} "
            f"{_pct(s['breakeven_win_rate']):>9} {_c(s['pnl_cents']):>8} "
            f"{_c(s['ev_cents']):>7} {entry:>12} {s['day_count']:4}  {verdict}"
        )

    lines.append("")
    lines.append("per setup and side")
    lines.append("-" * len(header))
    for name in sorted(stats["by_setup_direction"]):
        s = stats["by_setup_direction"][name]
        lines.append(
            f"{name:16} {s['alerts']:4} {s['closed']:6} {_pct(s['win_rate']):>6} "
            f"{_pct(s['breakeven_win_rate']):>9} {_c(s['pnl_cents']):>8} "
            f"{_c(s['ev_cents']):>7} {'':>12} {s['day_count']:4}"
        )

    lines.append("")
    lines.append("per asset")
    lines.append("-" * len(header))
    for name in sorted(stats["by_asset"]):
        s = stats["by_asset"][name]
        lines.append(
            f"{name:16} {s['alerts']:4} {s['closed']:6} {_pct(s['win_rate']):>6} "
            f"{_pct(s['breakeven_win_rate']):>9} {_c(s['pnl_cents']):>8} "
            f"{_c(s['ev_cents']):>7} {'':>12} {s['day_count']:4}"
        )

    money = (
        f"{'GROUP':16} {'n':>4} {'win%':>6} {'payoff':>8} {'PF':>7} "
        f"{'capital':>9} {'ROI':>8} {'P/L':>8}"
    )
    lines.append("")
    lines.append("per direction")
    lines.append("-" * len(money))
    for name in sorted(stats["by_direction"]):
        s = stats["by_direction"][name]
        lines.append(
            f"{name:16} {s['alerts']:4} {_pct(s['win_rate']):>6} "
            f"{_num(s['payoff_ratio']):>8} {_num(s['profit_factor']):>7} "
            f"{s['capital_cents']:>8.0f}c {_pct(s['roi_on_turnover']):>8} "
            f"{_c(s['pnl_cents']):>8}"
        )

    lines.append("")
    lines.append("per entry price")
    lines.append("-" * len(money))
    for name in ("00-09c", "10-19c", "20-29c", "30c+", "?"):
        s = stats["by_entry_bucket"].get(name)
        if not s:
            continue
        lines.append(
            f"{name:16} {s['alerts']:4} {_pct(s['win_rate']):>6} "
            f"{_num(s['payoff_ratio']):>8} {_num(s['profit_factor']):>7} "
            f"{s['capital_cents']:>8.0f}c {_pct(s['roi_on_turnover']):>8} "
            f"{_c(s['pnl_cents']):>8}"
        )

    without = stats["without_expiry_wins"]
    lines.append("")
    lines.append("without the alerts that expired in the money")
    lines.append("-" * len(money))
    lines.append(
        f"{'take profit':16} {without['alerts']:4} {_pct(without['win_rate']):>6} "
        f"{_num(without['payoff_ratio']):>8} {_num(without['profit_factor']):>7} "
        f"{without['capital_cents']:>8.0f}c {_pct(without['roi_on_turnover']):>8} "
        f"{_c(without['pnl_cents']):>8}"
    )

    lines.append("")
    lines.append("by settlement source (the win/loss rows)")
    lines.append("-" * len(money))
    for name in sorted(stats["by_settlement_source"]):
        s = stats["by_settlement_source"][name]
        lines.append(
            f"{name:16} {s['rows']:4} {'wins':>6} {s['wins']:>6} "
            f"{'losses':>7} {s['losses']:>6} {'':>8} {'':>8} {_c(s['pnl_cents']):>8}"
        )
    lines.append(
        "  (official = Kalshi's own result, bot = the price the bot read at"
        " the close, tp_exit = a take profit, not a settlement)"
    )

    lines.append("")
    lines.append(
        f"A threshold may only be moved when a setup has at least "
        f"{stats['min_alerts']} closed alerts over at least {stats['min_days']} "
        f"trading days.  Below that the numbers above are noise."
    )
    return lines


# ------------------------------------------------------------------ fees
def closed_rows(rows: Sequence[Dict[str, str]]) -> List[Dict[str, str]]:
    """The rows that carry a result - the fee of an open alert is not due."""
    return [row for row in rows if outcome_of(row) in _CLOSED]


def fee_stats(
    rows: Sequence[Dict[str, str]],
    source: str = "target",
) -> Dict[str, Dict[str, Any]]:
    """
    The fee-aware measurement of the closed rows, one entry per fee model.

    ``source`` decides how the take profit exit is priced: ``target`` (the
    price the alert asked for - the optimistic bound the journal books) or
    ``observed`` (the ask the bot actually saw when the target was hit - the
    price a taker would have paid).
    """
    closed = closed_rows(rows)
    out: Dict[str, Dict[str, Any]] = {}
    for key, model in MODELS.items():
        out[key] = summarize(closed, model, source=source)
    return out


def format_fee_block(
    rows: Sequence[Dict[str, str]],
    source: str = "target",
) -> List[str]:
    """
    The fee-aware block - the same measurement with the official fee in it.

    It is appended to the report only when it is asked for, so the plain
    report stays exactly what it was.
    """
    closed = closed_rows(rows)
    lines: List[str] = []
    lines.append("")
    lines.append("the same measurement with the official fee in it")
    lines.append("=" * 72)
    if not closed:
        lines.append("no closed alerts in the journal(s)")
        return lines
    header = (
        f"{'MODEL':26} {'n':>4} {'legs':>5} {'entry fee':>10} {'exit fee':>10} "
        f"{'total fee':>10} {'booked':>11} {'net':>11} {'ROI':>7}"
    )
    lines.append(header)
    lines.append("-" * len(header))
    stats = fee_stats(rows, source=source)
    for key, model in MODELS.items():
        s = stats[key]
        lines.append(
            f"{model.name:26} {s['closed']:4} {s['legs']:5} "
            f"{format_cents(s['entry_fee_cents']):>10} "
            f"{format_cents(s['exit_fee_cents']):>10} "
            f"{format_cents(s['fee_cents']):>10} "
            f"{format_cents(s['booked_pnl_cents']):>11} "
            f"{format_cents(s['net_pnl_cents']):>11} "
            f"{format_pct(s['roi_on_turnover']):>7}"
        )
    lines.append("")
    for key, model in MODELS.items():
        lines.append(f"  {model.name}: {model.description}")

    # per setup, with the direct member model - the common case
    lines.append("")
    lines.append("per setup, direct member")
    sub = (
        f"{'SETUP':16} {'n':>4} {'booked':>11} {'fees':>10} {'net':>11} "
        f"{'ROI':>7}"
    )
    lines.append(sub)
    lines.append("-" * len(sub))
    by_setup: Dict[str, List[Dict[str, str]]] = {}
    for row in closed:
        by_setup.setdefault(str(row.get("setup", "") or "?"), []).append(row)
    for name in sorted(by_setup):
        s = summarize(by_setup[name], MODELS["direct"], source=source)
        lines.append(
            f"{name:16} {s['closed']:4} "
            f"{format_cents(s['booked_pnl_cents']):>11} "
            f"{format_cents(s['fee_cents']):>10} "
            f"{format_cents(s['net_pnl_cents']):>11} "
            f"{format_pct(s['roi_on_turnover']):>7}"
        )

    lines.append("")
    lines.append(
        "  the take profit exit is modelled at the target price (the "
        "optimistic bound of the journal);"
    )
    lines.append(
        "  --fee-source observed uses the ask the bot actually saw instead."
    )
    lines.append(
        "  the fee is not slippage, and the journal has no order book depth:"
    )
    lines.append(
        "  whether a take profit would have been filled at all is not measured "
        "here."
    )
    lines.append(
        "  the numbers above are the booked results of the journal; the "
        "official"
    )
    lines.append(
        "  settlement can differ - see k15m/reconcile.py for the corrected P/L."
    )
    return lines


# --------------------------------------------------------------------- cli
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Per-setup statistics of the alert journal (read only)."
    )
    parser.add_argument(
        "journals", nargs="*", default=["logs/alerts.csv"],
        help="journal files (default: logs/alerts.csv)",
    )
    parser.add_argument(
        "--reference", default=None,
        help="the journal that wins when the same alert is in two files",
    )
    parser.add_argument(
        "--min-alerts", type=int, default=MIN_ALERTS,
        help=f"closed alerts a setup needs (default {MIN_ALERTS})",
    )
    parser.add_argument(
        "--min-days", type=int, default=MIN_DAYS,
        help=f"trading days a setup needs (default {MIN_DAYS})",
    )
    parser.add_argument("--since", default=None, help="only alerts after this time")
    parser.add_argument("--until", default=None, help="only alerts before this time")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument(
        "--fees", action="store_true",
        help=(
            "append the fee-aware measurement (the official Kalshi fee in "
            "the P/L).  The plain report is unchanged without it."
        ),
    )
    parser.add_argument(
        "--fee-source", choices=("target", "observed"), default="target",
        help=(
            "how the take profit exit is priced in the fee block: the target "
            "price of the alert (default) or the ask the bot actually saw"
        ),
    )
    args = parser.parse_args(argv)

    rows = read_journals(args.journals)
    reference = Path(args.reference).name if args.reference else None
    rows, dropped = dedupe(rows, reference=reference)
    rows = filter_rows(rows, since=args.since, until=args.until)
    stats = setup_stats(rows, min_alerts=args.min_alerts, min_days=args.min_days)
    stats["dropped_duplicates"] = dropped
    stats["journals"] = [str(path) for path in args.journals]
    stats["reference"] = reference

    if args.json:
        if args.fees:
            stats["fees"] = fee_stats(rows, source=args.fee_source)
        print(json.dumps(stats, indent=2, default=str))
        return 0

    for line in format_stats(stats):
        print(line)
    if dropped:
        print("")
        print(
            f"{dropped} duplicate row(s) were dropped "
            f"(the same alert seen by two bots)."
        )
        if not reference:
            print(
                "No --reference given: the rows of the first journal that holds "
                "the alert were kept.  Pass --reference <journal> to be explicit."
            )
    if args.fees:
        for line in format_fee_block(rows, source=args.fee_source):
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
