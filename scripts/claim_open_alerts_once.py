"""
One-off: let the new restart-recovery code settle the alerts that the
Windows bot left open, using the official Kalshi result.

Read-only towards Kalshi (GET /markets/{ticker}); the journal is backed up
before anything is written.
"""

import asyncio
import csv
import os
import shutil
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

# The .env carries the proxy (and the CA bundle) - it has to be in the
# environment before aiohttp is imported.
try:
    from dotenv import load_dotenv

    load_dotenv(REPO / ".env")
except Exception:  # noqa: BLE001
    pass

from k15m.bootstrap import ensure_ssl_env  # noqa: E402

ensure_ssl_env()

import aiohttp  # noqa: E402

from k15m.config import Config  # noqa: E402
from k15m.engine import Engine  # noqa: E402
from k15m.kalshi import KalshiClient  # noqa: E402
from k15m.logbook import Logbook  # noqa: E402
from k15m.reclaim import unsettled_rows  # noqa: E402

JOURNAL = REPO / "logs" / "alerts.csv"
BACKUPS = REPO / "logs" / "backups"


def rows_of(path):
    with path.open("r", newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


async def main():
    config = Config.load(str(REPO / "config.yaml"), settings=None)
    open_rows = unsettled_rows(JOURNAL)
    print(f"open rows before: {len(open_rows)}")
    for row in open_rows:
        print(f"  {row.get('alert_ts_iso','')} {row.get('asset')}/{row.get('setup')} "
              f"{row.get('direction')} {row.get('entry_ask_cents')}c {row.get('ticker')}")

    BACKUPS.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = BACKUPS / f"alerts-before-claim-{stamp}.csv"
    shutil.copy2(JOURNAL, backup)
    print(f"backup: {backup} ({backup.stat().st_size} bytes)")

    before = rows_of(JOURNAL)
    logbook = Logbook(JOURNAL)
    async with aiohttp.ClientSession() as session:
        client = KalshiClient(config.section("kalshi"), session)
        engine = Engine(config=config, logbook=logbook, kalshi_client=client)
        counts = await engine.claim_open_alerts(now=time.time())
        print("claim:", counts)

    after = rows_of(JOURNAL)
    print(f"rows before: {len(before)}  after: {len(after)}")
    missing = [r["ticker"] for r in before if r["ticker"] not in {a["ticker"] for a in after}]
    if missing:
        print("!! rows lost:", missing)
    for row in after:
        if row["ticker"] in {r["ticker"] for r in open_rows}:
            print(f"  {row['ticker']}: outcome={row['outcome']!r} pnl={row['pnl_cents']!r} "
                  f"settlement_price={row['settlement_price']!r}")
            print(f"    notes: {row['notes']}")


asyncio.run(main())
