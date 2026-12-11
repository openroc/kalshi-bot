"""
Kalshi connectivity diagnostics.

Run this on the machine that will host the bot (the VPS) and paste the
output back if something does not work:

    python scripts/probe_kalshi.py

It only touches READ endpoints.  It never sends an order.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from k15m.kalshi import KalshiClient, KalshiSigner, describe_transport_error, parse_contract  # noqa: E402

BASE = os.getenv("KALSHI_BASE_URL", "https://external-api.kalshi.com/trade-api/v2")
WS = os.getenv("KALSHI_WS_URL", "wss://external-api-ws.kalshi.com/trade-api/ws/v2")
SERIES = os.getenv("KALSHI_SERIES", "KXGOLD15M,KXSILVER15M")
PROXY = (os.getenv("KALSHI_PROXY") or os.getenv("HTTPS_PROXY") or "").strip() or None


async def main() -> int:
    print("== Kalshi diagnostics ==")
    print(f"REST base : {BASE}")
    print(f"WS  url   : {WS}")
    print(f"API key   : {'yes' if os.getenv('KALSHI_API_KEY_ID') else 'no (keyless)'}")
    print(f"Proxy     : {PROXY or 'none'}")
    print()

    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        # 1) raw reachability ------------------------------------------------
        for url in (BASE, "https://external-api.kalshi.com", "https://api.elections.kalshi.com"):
            try:
                async with session.get(url, proxy=PROXY) as resp:
                    print(f"GET {url} -> HTTP {resp.status}")
            except Exception as exc:  # noqa: BLE001
                print(f"GET {url} -> FAILED: {describe_transport_error(exc)}")
        print()
        print("If every host fails with a timeout/refused, this network cannot")
        print("reach Kalshi (e.g. a mainland-China connection).  Either run the")
        print("bot on a VPS outside the mainland or set KALSHI_PROXY to a local proxy.")
        print()

        # 2) raw market payload ---------------------------------------------
        for series in [s.strip() for s in SERIES.split(",") if s.strip()]:
            url = f"{BASE}/markets"
            params = {"series_ticker": series, "status": "open", "limit": 3}
            print(f"\n-- GET {url} {params}")
            try:
                async with session.get(url, params=params, proxy=PROXY) as resp:
                    body = await resp.text()
                    print(f"HTTP {resp.status}")
                    try:
                        payload = json.loads(body)
                    except json.JSONDecodeError:
                        print(body[:800])
                        continue
                    markets = payload.get("markets") or []
                    print(f"{len(markets)} markets")
                    for market in markets:
                        print("   raw:", json.dumps(market)[:400])
                        contract = parse_contract(market)
                        print(
                            f"   -> ticker={contract.ticker} target={contract.target_price} "
                            f"yes_bid={contract.yes_bid} yes_ask={contract.yes_ask} "
                            f"no_bid={contract.no_bid} no_ask={contract.no_ask} "
                            f"open={contract.open_time} close={contract.close_time}"
                        )
            except Exception as exc:  # noqa: BLE001
                print(f"FAILED: {describe_transport_error(exc)}")

        # 3) websocket handshake --------------------------------------------
        headers = {}
        key_id = os.getenv("KALSHI_API_KEY_ID")
        pem = os.getenv("KALSHI_PRIVATE_KEY")
        if key_id and pem:
            try:
                signer = KalshiSigner(key_id, pem.replace("\\n", "\n"))
                headers = signer.headers("GET", "/trade-api/ws/v2")
                print("\n== websocket (authenticated) ==")
            except Exception as exc:  # noqa: BLE001
                print(f"\nsigner failed: {exc}")
                headers = {}
        else:
            print("\n== websocket (no API key -> expect a rejection) ==")

        try:
            import websockets

            async with websockets.connect(WS, additional_headers=headers, proxy=PROXY) as ws:
                print(f"connected to {WS}")
                await ws.send(json.dumps({
                    "id": 1,
                    "cmd": "subscribe",
                    "params": {"channels": ["ticker", "orderbook_delta"],
                               "market_tickers": ["KXGOLD15M-DEMO"]},
                }))
                for _ in range(3):
                    raw = await asyncio.wait_for(ws.recv(), timeout=10)
                    print("<-", str(raw)[:300])
        except Exception as exc:  # noqa: BLE001
            print(f"websocket FAILED: {describe_transport_error(exc)}")
            print("hint: the websocket needs an API key (KALSHI_API_KEY_ID + KALSHI_PRIVATE_KEY).")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
