"""
Read a live order book and write it to the depth sidecar.

The probe answers the question "does the order book of a live market look
like what the parser expects?" without starting the bot: it picks an open
market, reads its book, prints the top of both sides and writes one sample
into a file in the format of ``logs/depth.csv``.

It only reads.  The client refuses every trading endpoint, so this script
cannot place an order even by accident.

    python scripts/probe_depth.py                 # the first open gold market
    python scripts/probe_depth.py --ticker KX...  # one market
    python scripts/probe_depth.py --out logs/depth_probe.csv

The markets of Kalshi are not reachable from every network.  When the read
times out, set the proxy the bot uses::

    KALSHI_PROXY=http://127.0.0.1:1080 python scripts/probe_depth.py
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from k15m.config import Config  # noqa: E402
from k15m.depth import DepthRecorder, parse_orderbook  # noqa: E402
from k15m.kalshi import KalshiClient  # noqa: E402


async def _probe(ticker: str | None, out: Path, series: str) -> int:
    config = Config.load(REPO / "config.yaml", settings=None)
    import aiohttp

    async with aiohttp.ClientSession() as session:
        client = KalshiClient(config.section("kalshi"), session)
        if ticker is None:
            markets = await client.get_markets(series, status="open", limit=5)
            if not markets:
                print(f"no open {series} market")
                return 1
            ticker = str(markets[0].get("ticker"))
        print(f"ticker: {ticker}")

        payload = await client.get_orderbook(ticker, timeout=8.0)
        print(f"payload keys: {list(payload.keys())}")

        snapshot = parse_orderbook(payload, ticker=ticker, ts=time.time())
        if snapshot is None:
            print("NO SNAPSHOT - the parser found no book")
            print(str(payload)[:400])
            return 2

        print(f"yes bid {snapshot.yes_bid_cents}c x {snapshot.yes_bid_size}")
        print(f"yes ask {snapshot.yes_ask_cents}c x {snapshot.yes_ask_size}")
        print(f"no  bid {snapshot.no_bid_cents}c x {snapshot.no_bid_size}")
        print(f"no  ask {snapshot.no_ask_cents}c x {snapshot.no_ask_size}")
        print(f"levels: yes {snapshot.yes_levels}, no {snapshot.no_levels}")
        print(
            "depth3: yes bid "
            f"{snapshot.yes_bid_depth3}, yes ask {snapshot.yes_ask_depth3}"
        )

        recorder = DepthRecorder(out)
        written = recorder.record(
            snapshot, event="entry", asset="gold", direction="YES"
        )
        print(f"written to {out}: {written}")
        if written:
            print(out.read_text(encoding="utf-8")[:600])
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ticker", default=None, help="the market to read")
    parser.add_argument(
        "--series",
        default="KXGOLD15M",
        help="the series to pick a market from (default: KXGOLD15M)",
    )
    parser.add_argument(
        "--out",
        default=str(REPO / "logs" / "depth_probe.csv"),
        help="where the sample is written (default: logs/depth_probe.csv)",
    )
    args = parser.parse_args(argv)
    return asyncio.run(_probe(args.ticker, Path(args.out), args.series))


if __name__ == "__main__":
    raise SystemExit(main())
