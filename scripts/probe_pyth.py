"""
Pyth diagnostics.

Connects to the Pyth Lazer websocket with the key from `.env` and prints the
RAW messages for the metals feeds, so the payload shape can be verified
against a live stream (the bot only parses the fields it needs).

Usage:

    python scripts/probe_pyth.py                 # 30 seconds, spot gold + silver
    python scripts/probe_pyth.py --seconds 60    # longer
    python scripts/probe_pyth.py --rest          # Hermes REST instead of the websocket
    python scripts/probe_pyth.py --ids 3153      # a gated feed (needs pyth-indices)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import websockets
except ImportError:  # pragma: no cover
    print("websockets is not installed - run: pip install -r requirements.txt")
    raise SystemExit(1)

from dotenv import load_dotenv  # noqa: E402

LAZER_HOSTS = ["pyth-lazer-0.dourolabs.app", "pyth-lazer-1.dourolabs.app", "pyth-lazer-2.dourolabs.app"]

# Lazer feed ids we know.  The spot feeds work with a normal/free key; the
# metal *index* feeds need the "pyth-indices" entitlement and are refused
# with "Not entitled" otherwise.
FEEDS = {
    346: ("Metal.XAU/USD", "765d2ba906dbc32ca17cc11f5310a89e9ee1f6420508c63861f2f8ba4ee34bb2"),
    345: ("Metal.XAG/USD", "f2fb02c32b055c805e7238d628e5e9dadef274376114eb1f012337cabe93871e"),
    3153: ("Metal.Index.GOLD/USD", "fa0f57505be633c026896e15afef2c7ce2cf8ff9a45349d1da737f4f01266b01"),
    3154: ("Metal.Index.SILVER/USD", "6afca47e1c79ecd0d2844327efb463478417a9d498dfb0915ce5e88ae6d952d3"),
}
DEFAULT_IDS = [346, 345]  # spot gold / spot silver


async def probe_websocket(key: str, ids, seconds: float) -> int:
    for host in LAZER_HOSTS:
        url = f"wss://{host}/v1/stream"
        try:
            async with websockets.connect(
                url,
                additional_headers={"Authorization": f"Bearer {key}"},
                ping_interval=20,
                ping_timeout=20,
                open_timeout=15,
            ) as ws:
                print(f"connected to {url}")
                payload = {
                    "type": "subscribe",
                    "subscriptionId": 1,
                    "priceFeedIds": ids,
                    "properties": ["price", "feedUpdateTimestamp"],
                    "formats": [],
                    "channel": "fixed_rate@200ms",
                    "ignoreInvalidFeeds": True,
                }
                await ws.send(json.dumps(payload))
                deadline = asyncio.get_event_loop().time() + seconds
                shown = 0
                while asyncio.get_event_loop().time() < deadline:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                    except asyncio.TimeoutError:
                        continue
                    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
                    print(text[:800])
                    shown += 1
                    if shown >= 6:
                        break
                if shown:
                    return 0
                print(f"{host}: connected but no messages in {seconds:.0f}s")
        except Exception as exc:  # noqa: BLE001
            print(f"{host} failed: {type(exc).__name__}: {exc}")
    print("no Lazer host answered - is the network blocking dourolabs.app?")
    return 2


async def probe_rest(key: str, ids, seconds: float) -> int:
    """Hermes REST fallback (used when the websocket is unreachable)."""
    import aiohttp

    async with aiohttp.ClientSession() as session:
        for feed_id in ids:
            hermes_id = FEEDS.get(int(feed_id), ("", ""))[1]
            if not hermes_id:
                print(f"no hermes id known for {feed_id}")
                continue
            url = f"https://hermes.pyth.network/v2/updates/price/latest?ids[]={hermes_id}&parsed=true"
            try:
                async with session.get(
                    url,
                    headers={"Authorization": f"Bearer {key}"},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    body = await resp.text()
                print(f"hermes {feed_id}: HTTP {resp.status} {body[:400]}")
            except Exception as exc:  # noqa: BLE001
                print(f"hermes {feed_id} failed: {type(exc).__name__}: {exc}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Pyth Lazer diagnostics")
    parser.add_argument("--seconds", type=float, default=30.0)
    parser.add_argument("--rest", action="store_true", help="probe the Hermes REST endpoint")
    parser.add_argument("--ids", default=",".join(str(i) for i in DEFAULT_IDS))
    args = parser.parse_args()

    load_dotenv()
    key = os.getenv("PYTH_API_KEY", "").strip()
    if not key:
        print("PYTH_API_KEY is not set (put it in .env - free key at https://app.pyth.com)")
        return 1
    ids = [int(part) for part in args.ids.split(",") if part.strip()]

    if args.rest:
        return asyncio.run(probe_rest(key, ids, args.seconds))
    return asyncio.run(probe_websocket(key, ids, args.seconds))


if __name__ == "__main__":
    raise SystemExit(main())
