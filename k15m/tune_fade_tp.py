"""
Tune the fade take profit against the recorded fade alerts (read only).

The fade setup buys the *cheap* side after an overreaction, so the question
is the mirror image of the dip tuner: what would the P/L have been if the
fade had taken profit at N cents instead of the configured level?

The traded side comes from the journal row (``direction``), so the NO side
and the YES side are valued with the right quote:

  * YES side -> the peak is the highest ``yes_ask`` (high_dollars).
  * NO  side -> the candlestick payload carries no ``no_ask`` field, so the
    NO ask is derived the way the bot itself derives it:
    ``no_ask = 100 - yes_bid``.  The peak of the NO ask is therefore
    ``100 - min(yes_bid.low)``.

A take profit that was not reached falls back to the *official* Kalshi
settlement of the contract (holding to expiry), exactly like the dip tuner:
a row the bot closed early at its own target price has no expiry outcome of
its own, so the official result decides what holding to expiry would have
paid.

Read only: GET /markets/{ticker} and the public candlesticks endpoint only.
No trading endpoint is ever touched and the journal is not modified.

    python scripts/tune_fade_tp.py --logbook logs/alerts.csv --levels 10-30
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
    "Read-only replay of the recorded fade alerts; the journal is not modified.",
    "The NO-side peak is derived as 100 - min(yes_bid.low), the same way the "
    "bot derives no_ask; the real book can be a cent away from that.",
    "A take profit that counts as hit includes the natural convergence of the "
    "price towards its settlement in the last minutes of the window.",
    "strict/wide bracket the sampling uncertainty of the 8s poll.",
    "P/L is per contract, without fees or slippage.",
]


# ----------------------------------------------------------------- journal
def read_rows(
    logbook: str | os.PathLike,
    setup: str = "fade",
    direction: Optional[str] = None,
) -> List[Dict[str, str]]:
    """All rows of one setup (and optionally one direction), oldest first."""
    path = Path(logbook)
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    out = []
    for row in rows:
        if (row.get("setup") or "").strip().lower() != setup:
            continue
        if direction and (row.get("direction") or "").strip().upper() != direction.upper():
            continue
        out.append(row)
    return out


def official_pnl_cents(
    row: Dict[str, str],
    official_result: Optional[str],
) -> Optional[int]:
    """
    What the row would have paid if it had been held to expiry.

    Direction aware: a NO row wins when Kalshi settled "no".
    """
    try:
        entry = int(float(row.get("entry_ask_cents") or 0))
    except ValueError:
        return None
    result = (official_result or "").strip().lower()
    if result not in ("yes", "no"):
        return None
    side = (row.get("direction") or "").strip().upper()
    won = (side == "YES" and result == "yes") or (side == "NO" and result == "no")
    return (100 - entry) if won else -entry


# --------------------------------------------------------------- candlesticks
def _cents(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(round(float(value) * 100))
    except (TypeError, ValueError):
        return None


def _side_high(candle: Dict[str, Any], side: str) -> Optional[int]:
    """
    The highest ask of the traded side inside one candle.

    YES -> yes_ask.high_dollars.
    NO  -> 100 - yes_bid.low_dollars (the candlestick payload has no no_ask).
    """
    if side == "YES":
        ask = candle.get("yes_ask") or {}
        return _cents(ask.get("high_dollars"))
    bid = candle.get("yes_bid") or {}
    low = _cents(bid.get("low_dollars"))
    if low is None:
        return None
    return max(0, 100 - low)


async def fetch_path(
    client: KalshiClient,
    ticker: str,
    alert_ts: float,
    close_ts: float,
    side: str,
) -> Dict[str, Optional[int]]:
    """
    Highest ask of the traded side the bot could have seen after the alert.

    Returns ``strict`` (candles after the alert minute) and ``wide`` (the
    alert minute included) in cents.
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
                alert_minute_high = _side_high(candle, side)
            continue
        if close_ts and end - 60 >= close_ts:
            continue  # settled already: the quote is a sentinel, not a trade
        high = _side_high(candle, side)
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
    known = 0
    for row, path, hold_value in trades:
        entry = int(float(row["entry_ask_cents"]))
        if hold_value is None:
            continue
        known += 1
        hold += hold_value
        peak = path.get(basis)
        if peak is not None and peak >= entry + level:
            hits += 1
            pnl += level
        else:
            pnl += hold_value
    return {
        "level": level,
        "basis": basis,
        "hits": hits,
        "n": known,
        "pnl": pnl,
        "hold": hold,
    }


# ---------------------------------------------------------------------- main
def _resolve_input(value: str, default: str) -> Path:
    """Resolve an input path (current directory first, checkout root second)."""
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
    rows = read_rows(logbook, setup=args.setup, direction=args.direction)
    if not rows:
        print(f"no {args.setup} alerts in the journal - nothing to tune")
        return 0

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
            side = (row.get("direction") or "YES").strip().upper()
            alert_ts = float(row["alert_ts"])
            market = await client.get_market(ticker)
            close_ts = _parse_iso_ts(market.get("close_time") or "")
            official = market.get("result")
            path = await fetch_path(client, ticker, alert_ts, close_ts, side)
            hold_value = official_pnl_cents(row, official)
            trades.append((row, path, hold_value))
            entry = int(float(row["entry_ask_cents"]))
            print(
                f"{ticker:32s} {side:3s} entry {entry:3d}c  peak after alert "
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
    known = base["n"]
    print("-" * 56)
    print(f"hold to expiry: {base['hold']}c over {known} {args.setup} alerts with a known settlement")
    print()
    for line in CAVEATS:
        print(f"  - {line}")
    return 0


def _fmt(value: Optional[int]) -> str:
    return "-" if value is None else f"{value}c"


def _fmt_official(result: Optional[str]) -> str:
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
    parser.add_argument("--setup", default="fade", help="setup to tune")
    parser.add_argument("--direction", default=None, help="only this direction (YES/NO)")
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
    parser.add_argument("--levels", default="10-30", help="take profit levels to test")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    args.levels = _levels(args.levels)
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
