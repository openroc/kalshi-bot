"""
Tune the dip take profit against the recorded dip alerts (read only).

The dip setup was the only one without an exit: it was held to expiry and
every recorded dip lost.  This module replays the *real* price path of every
dip alert in the journal (read-only Kalshi candlesticks) and answers one
question: if the dip had a take profit of N cents, what would the P/L have
been?

Two readings are reported for every level, because they bracket the truth:

  * strict   - only the candles *after* the alert minute count.  The bot
               polls every 8s, so this is the pessimistic end: it assumes
               the spike was already over when the alert fired.
  * wide     - the alert minute counts as well, i.e. the spike happened
               after the alert inside the same minute.  This is the
               optimistic end.

The last candle of a settled market reports a 100c ask (a settlement
sentinel, not a tradable quote), so candles at or after the contract's
close time are dropped.

Read only: GET /markets/{ticker} and GET /series/{s}/markets/{t}/candlesticks
only.  No trading endpoint is ever touched and the journal is not modified.

    python scripts/tune_dip_tp.py
    python scripts/tune_dip_tp.py --logbook logs/alerts.csv --levels 1-12
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# Allow running the script from a checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

# Importing the Kalshi client also runs the SSL bootstrap (k15m/bootstrap.py):
# aiohttp freezes its CA bundle at import time, so SSL_CERT_FILE has to be
# exported before this import happens.
from .kalshi import KalshiClient  # noqa: E402

#: Root of the checkout - the default place for .env, config.yaml and logs.
REPO_ROOT = Path(__file__).resolve().parent.parent

CAVEATS = [
    "Read-only replay of the recorded dip alerts; the journal is not modified.",
    "The dip sample is tiny (a handful of alerts), so this exposes structure, "
    "not a statistical edge.",
    "strict/wide bracket the sampling uncertainty of the 8s poll: the real "
    "result sits between them.",
    "P/L is per contract, without fees or slippage.",
]


# ----------------------------------------------------------------- journal
def read_rows(logbook: str | os.PathLike) -> List[Dict[str, str]]:
    """All dip rows of the alert journal, oldest first."""
    path = Path(logbook)
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    return [r for r in rows if (r.get("setup") or "").strip().lower() == "dip"]


def hold_pnl_cents(row: Dict[str, str], official_result: Optional[str] = None) -> Optional[int]:
    """
    What the dip would have paid if it had been held to expiry.

    A row that was closed early (outcome "tp") or is still open has no
    expiry outcome of its own, so the *official* Kalshi result of the
    contract decides what holding to expiry would have paid.  Without it
    those rows were skipped and the counterfactual silently dropped the
    very trade that hit its take profit.
    """
    outcome = (row.get("outcome") or "").strip().lower()
    try:
        entry = int(float(row.get("entry_ask_cents") or 0))
    except ValueError:
        return None
    if outcome == "win":
        return 100 - entry
    if outcome == "loss":
        return -entry
    result = (official_result or "").strip().lower()
    if result == "yes":
        return 100 - entry
    if result == "no":
        return -entry
    return None


# --------------------------------------------------------------- candlesticks
def _cents(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(round(float(value) * 100))
    except (TypeError, ValueError):
        return None


def candle_high(candle: Dict[str, Any]) -> Optional[int]:
    ask = candle.get("yes_ask") or {}
    return _cents(ask.get("high_dollars"))


def candle_close(candle: Dict[str, Any]) -> Optional[int]:
    ask = candle.get("yes_ask") or {}
    return _cents(ask.get("close_dollars"))


async def fetch_path(
    client: KalshiClient,
    ticker: str,
    alert_ts: float,
    close_ts: float,
) -> Dict[str, Optional[int]]:
    """
    Highest YES ask the bot could have seen after the alert.

    Returns ``strict`` (candles after the alert minute) and ``wide``
    (the alert minute included) in cents.
    """
    series = ticker.split("-")[0]
    params = {
        "start_ts": int(alert_ts - 120),
        "end_ts": int(alert_ts + 1800),
        "period_interval": 1,
    }
    payload = await client._get(f"/series/{series}/markets/{ticker}/candlesticks", params)
    candles = payload.get("candlesticks") or []

    alert_minute_end = (int(alert_ts // 60) + 1) * 60
    strict: Optional[int] = None
    alert_minute_high: Optional[int] = None
    for candle in candles:
        end = float(candle.get("end_period_ts") or 0)
        if end <= alert_minute_end:
            if end == alert_minute_end:
                alert_minute_high = candle_high(candle)
            continue
        if close_ts and end - 60 >= close_ts:
            continue  # settled already: the 100c ask is a sentinel, not a quote
        high = candle_high(candle)
        if high is None:
            continue
        strict = high if strict is None else max(strict, high)

    wide = strict
    if alert_minute_high is not None:
        wide = alert_minute_high if wide is None else max(wide, alert_minute_high)
    return {"strict": strict, "wide": wide}


# ------------------------------------------------------------- counterfactual
def simulate(
    trades: Sequence[Tuple[Dict[str, str], Dict[str, Optional[int]], Optional[int]]],
    level: int,
    basis: str,
) -> Dict[str, Any]:
    """P/L of a take profit of `level` cents over the given trades."""
    hits = 0
    pnl = 0
    hold = 0
    for row, path, hold_value in trades:
        entry = int(float(row["entry_ask_cents"]))
        if hold_value is None:
            continue
        hold += hold_value
        peak = path.get(basis)
        if peak is not None and peak >= entry + level:
            hits += 1
            pnl += level
        else:
            pnl += hold_value
    return {"level": level, "basis": basis, "hits": hits, "pnl": pnl, "hold": hold}


# ---------------------------------------------------------------------- main
def _resolve_input(value: str, default: str) -> Path:
    """
    Resolve an input path.

    Relative paths are looked up in the current directory first and in the
    checkout root second, so the tool also works when it is started from
    somewhere else (``/Users/roc/code/kalshi-alerts/scripts/tune_dip_tp.py``
    without a ``cd``).
    """
    raw = str(value or default)
    path = Path(raw)
    if path.is_absolute() or path.exists():
        return path
    alt = REPO_ROOT / path
    return alt if alt.exists() else path


async def run(args: argparse.Namespace) -> int:
    env_path = _resolve_input(args.env, ".env")
    load_dotenv(env_path)
    logbook = _resolve_input(args.logbook, "logs/alerts.csv")
    rows = read_rows(logbook)
    if not rows:
        print("no dip alerts in the journal - nothing to tune")
        return 0

    # The proxy may live in config.yaml (kalshi.proxy) or in the environment
    # (KALSHI_PROXY / HTTPS_PROXY) - the client checks both, so pass the
    # configured one through.
    proxy = ""
    config_path = _resolve_input(args.config, "config.yaml")
    if config_path.exists():
        try:
            proxy = str(_yaml_get(config_path, "kalshi.proxy") or "")
        except Exception:  # noqa: BLE001 - a broken config must not kill the tool
            proxy = ""
    cfg = {"base_url": args.base_url, "proxy": proxy}
    trades: List[Tuple[Dict[str, str], Dict[str, Optional[int]], Optional[int]]] = []
    async with _session() as session:
        client = KalshiClient(cfg, session)
        for row in rows:
            ticker = row["ticker"]
            alert_ts = float(row["alert_ts"])
            market = await client.get_market(ticker)
            close_ts = 0.0
            raw_close = market.get("close_time")
            if raw_close:
                close_ts = _parse_iso_ts(raw_close)
            official = market.get("result")
            path = await fetch_path(client, ticker, alert_ts, close_ts)
            hold_value = hold_pnl_cents(row, official)
            trades.append((row, path, hold_value))
            entry = int(float(row["entry_ask_cents"]))
            print(
                f"{ticker:32s} entry {entry:3d}c  peak after alert "
                f"strict={_fmt(path['strict'])} wide={_fmt(path['wide'])}  "
                f"official={_fmt_official(official)}  hold={_fmt(hold_value)}"
            )

    print()
    print(f"{'tp':>4} | {'strict hits':>11} {'strict P/L':>10} | {'wide hits':>9} {'wide P/L':>9}")
    print("-" * 56)
    for level in args.levels:
        s = simulate(trades, level, "strict")
        w = simulate(trades, level, "wide")
        print(
            f"{level:>4}c | {s['hits']:>11} {s['pnl']:>9}c | {w['hits']:>9} {w['pnl']:>8}c"
        )
    base = simulate(trades, 0, "strict")
    known = sum(1 for _row, _path, hold in trades if hold is not None)
    print("-" * 56)
    print(f"hold to expiry: {base['hold']}c over {known} dip alerts with a known settlement")
    print()
    for line in CAVEATS:
        print(f"  - {line}")
    return 0


def _fmt(value: Optional[int]) -> str:
    return "-" if value is None else f"{value}c"


def _fmt_official(result: Optional[str]) -> str:
    """The official Kalshi result ("yes" / "no") as a short label."""
    text = (result or "").strip().lower()
    if not text:
        return "-"
    return "YES" if text == "yes" else "NO" if text == "no" else text


def _yaml_get(path: Path, dotted: str) -> Any:
    """Read a dotted key from the config file (without the full Config)."""
    import yaml

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    node: Any = raw
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _parse_iso_ts(value: str) -> float:
    """ISO-8601 timestamp -> epoch seconds (UTC)."""
    from datetime import datetime, timezone

    text = str(value).strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0


def _session():
    import aiohttp

    return aiohttp.ClientSession()


def _levels(spec: str) -> List[int]:
    """'1-12' or '1,3,5' -> list of levels."""
    out: List[int] = []
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            low, _, high = part.partition("-")
            out.extend(range(int(low), int(high) + 1))
        else:
            out.append(int(part))
    return out or list(range(1, 13))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--logbook", default="logs/alerts.csv", help="alert journal to read")
    parser.add_argument("--env", default=".env", help="env file with KALSHI_PROXY etc.")
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="config file to read kalshi.proxy from (optional)",
    )
    parser.add_argument(
        "--base-url",
        default=os.getenv("KALSHI_BASE_URL", "https://external-api.kalshi.com/trade-api/v2"),
        help="Kalshi API base url (read-only endpoints)",
    )
    parser.add_argument("--levels", default="1-12", help="take profit levels to test")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    args.levels = _levels(args.levels)
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
