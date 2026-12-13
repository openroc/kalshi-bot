"""
Settle the alerts a restart left open in the journal, without restarting
the bot.

The bot does this by itself on startup (and once a minute); this script is
for the case where you do not want to restart it right now, or for a
journal that is not the live one (an archive file, for instance).

Read-only towards Kalshi (GET /markets/{ticker}); the journal is backed up
before anything is written.

    python scripts/claim_open_alerts_once.py
    python scripts/claim_open_alerts_once.py --logbook logs/archive/alerts-legacy.csv

Caution: the bot rewrites the whole journal file when it books an outcome,
so running this while the bot appends to the same file can lose a row that
is appended in between.  The script checks the row count afterwards and
says so when something went missing.
"""

import argparse
import asyncio
import csv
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

BACKUPS = REPO / "logs" / "backups"


def rows_of(path):
    with path.open("r", newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


async def main(journal: Path):
    config = Config.load(str(REPO / "config.yaml"), settings=None)
    open_rows = unsettled_rows(journal)
    print(f"journal: {journal}")
    print(f"open rows before: {len(open_rows)}")
    for row in open_rows:
        print(f"  {row.get('alert_ts_iso','')} {row.get('asset')}/{row.get('setup')} "
              f"{row.get('direction')} {row.get('entry_ask_cents')}c {row.get('ticker')}")

    BACKUPS.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = BACKUPS / f"{journal.stem}-before-claim-{stamp}.csv"
    shutil.copy2(journal, backup)
    print(f"backup: {backup} ({backup.stat().st_size} bytes)")

    before = rows_of(journal)
    logbook = Logbook(journal)
    async with aiohttp.ClientSession() as session:
        client = KalshiClient(config.section("kalshi"), session)
        engine = Engine(config=config, logbook=logbook, kalshi_client=client)
        counts = await engine.claim_open_alerts(now=time.time())
        print("claim:", counts)

    after = rows_of(journal)
    print(f"rows before: {len(before)}  after: {len(after)}")
    missing = [r["ticker"] for r in before if r["ticker"] not in {a["ticker"] for a in after}]
    if missing:
        print("!! rows lost:", missing)
    for row in after:
        if row["ticker"] in {r["ticker"] for r in open_rows}:
            print(f"  {row['ticker']}: outcome={row['outcome']!r} pnl={row['pnl_cents']!r} "
                  f"settlement_price={row['settlement_price']!r}")
            print(f"    notes: {row['notes']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--logbook", default=str(REPO / "logs" / "alerts.csv"),
                        help="the journal to repair (default: logs/alerts.csv)")
    args = parser.parse_args()
    asyncio.run(main(Path(args.logbook)))
