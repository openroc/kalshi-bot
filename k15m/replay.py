"""
Paper / replay mode.

Two parts:

* ``Recorder``  - writes the raw feed (Pyth ticks + Kalshi quotes) to a JSONL
  file.  Run it next to the live bot (``--record``) to capture sessions you
  can replay later without touching the network again.

* ``ReplayDriver`` - feeds a recorded file back into the engine, tick by
  tick, so you can test the rules on historical data.  The engine code is
  identical in live and replay mode.

Record format (one JSON object per line):

    {"ts": 1765300000.0, "type": "pyth",   "asset": "gold", "price": 2650.5}
    {"ts": 1765300000.0, "type": "market", "asset": "gold", "ticker": "KXGOLD15M-...",
     "target_price": 2651.0, "yes_bid": 8, "yes_ask": 10, "no_bid": 90, "no_ask": 10,
     "open_time": 1765299600.0, "close_time": 1765300500.0}

``synthesize_session`` writes a small, deterministic demo session so you can
try the replay mode immediately, before you have recorded any real data.
"""

from __future__ import annotations

import json
import logging
import random
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .engine import Engine
from .indicators import PriceSeries
from .kalshi import Contract

log = logging.getLogger("k15m.replay")


# ------------------------------------------------------------------ record
class Recorder:
    """
    Append-only JSONL writer for the raw feed.

    Two things keep the file usable on a machine that runs for weeks:

    * the price ticks are **downsampled to one per second per asset**.  A
      Pyth feed pushes up to 20 ticks/s, which would be ~700 MB/day for
      nine assets; the bot itself only looks at the price every few
      seconds, and the full resolution stays in ``data/price_<asset>.csv``.
    * a market snapshot is written **only when the quote actually
      changed**.  The loop runs every second, but a quote moves a few
      times a minute, so the recorded file stays in the tens of MB/day.
    """

    #: One price tick per asset and second is enough for a replay.
    PYTH_MIN_INTERVAL_S = 1.0

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("a", encoding="utf-8")
        self._count = 0
        self._last_pyth_ts: Dict[str, float] = {}
        self._last_market: Dict[str, tuple] = {}

    def write(self, event: Dict[str, Any]) -> None:
        self._fh.write(json.dumps(event, separators=(",", ":")) + "\n")
        self._count += 1
        if self._count % 100 == 0:
            self._fh.flush()

    def pyth(self, asset: str, ts: float, price: float) -> None:
        ts = float(ts)
        last = self._last_pyth_ts.get(asset)
        if last is not None and (ts - last) < self.PYTH_MIN_INTERVAL_S:
            return
        self._last_pyth_ts[asset] = ts
        self.write({"ts": round(ts, 3), "type": "pyth", "asset": asset, "price": float(price)})

    def market(self, asset: str, contract: Contract) -> None:
        snapshot = (
            contract.ticker,
            contract.target_price,
            contract.yes_bid,
            contract.yes_ask,
            contract.no_bid,
            contract.no_ask,
            contract.volume,
        )
        if self._last_market.get(asset) == snapshot:
            return
        self._last_market[asset] = snapshot
        self.write(
            {
                "ts": round(time.time(), 3),
                "type": "market",
                "asset": asset,
                "ticker": contract.ticker,
                "event_ticker": contract.event_ticker,
                "series_ticker": contract.series_ticker,
                "target_price": contract.target_price,
                "yes_bid": contract.yes_bid,
                "yes_ask": contract.yes_ask,
                "no_bid": contract.no_bid,
                "no_ask": contract.no_ask,
                "open_time": contract.open_time,
                "close_time": contract.close_time,
                "volume": contract.volume,
            }
        )

    def close(self) -> None:
        try:
            self._fh.flush()
            self._fh.close()
        except OSError:
            pass


# ------------------------------------------------------------------ replay
def load_events(path: str | Path) -> List[Dict[str, Any]]:
    """Read a recorded session file into a list of events sorted by time."""
    events: List[Dict[str, Any]] = []
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"replay file not found: {p}")
    with p.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                events.append(event)
    events.sort(key=lambda e: float(e.get("ts", 0)))
    return events


class ReplayDriver:
    """Replays a recorded session through the engine."""

    def __init__(self, engine: Engine, events: Iterable[Dict[str, Any]]) -> None:
        self.engine = engine
        self.events = list(events)
        self.alerts = 0

    async def run(self) -> List[Any]:
        fired = []
        for event in self.events:
            ts = float(event.get("ts", 0))
            kind = event.get("type")

            if kind == "pyth":
                asset = str(event.get("asset"))
                price = event.get("price")
                if price is None:
                    continue
                series = self.engine.series.get(asset)
                if series is None:
                    series = PriceSeries()
                    self.engine.series[asset] = series
                series.add(ts, float(price))

            elif kind == "market":
                asset = str(event.get("asset"))
                ticker = str(event.get("ticker", ""))
                # Update the contract in place: a recorded session contains
                # one market event every few seconds and we do not want to
                # pile up a new object for every single one of them.
                contract = self.engine.contract_by_ticker(ticker)
                if contract is None:
                    contract = Contract(ticker=ticker)
                    self.engine.set_contract(asset, contract)
                contract.event_ticker = str(event.get("event_ticker", ""))
                contract.series_ticker = str(event.get("series_ticker", ""))
                # Only overwrite a field when the recording actually carries
                # it, so a partial market event cannot wipe a good quote.
                for field_name in ("target_price", "yes_bid", "yes_ask", "no_bid", "no_ask"):
                    if event.get(field_name) is not None:
                        setattr(contract, field_name, event.get(field_name))
                contract.open_time = float(event.get("open_time", 0) or 0)
                contract.close_time = float(event.get("close_time", 0) or 0)
                contract.volume = int(event.get("volume", 0) or 0)
                contract.updated_ts = ts
                self.engine.set_contract(asset, contract)

            result = await self.engine.tick(ts)
            if result:
                self.alerts += len(result)
                fired.extend(result)
            await self.engine.check_open_alerts(ts)
        return fired


# --------------------------------------------------------------- synthetic
def synthesize_session(
    path: str | Path,
    assets: Optional[List[str]] = None,
    windows: int = 3,
    start_ts: Optional[float] = None,
    seed: int = 7,
) -> Path:
    """
    Write a deterministic demo session that contains a textbook dip reversal.

    The shape of each 15 minute window:

        0-5 min    price above the target, odds around 55c
        5-9 min    price falls below the target, YES collapses to ~10c
        9-11 min   price bounces back up (still below the target)
                   -> Setup A fires
        11-15 min  price recovers above the target, odds climb back

    It is only a demo of the plumbing - real data comes from ``--record``.
    """
    assets = assets or ["gold", "silver"]
    start_ts = start_ts if start_ts is not None else time.time() - windows * 900
    bases = {"gold": 2650.0, "silver": 41.0}
    targets = {"gold": 2651.0, "silver": 41.05}
    rng = random.Random(seed)

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8") as fh:
        def emit(event: Dict[str, Any]) -> None:
            fh.write(json.dumps(event, separators=(",", ":")) + "\n")

        for w in range(windows):
            win_start = start_ts + w * 900
            win_end = win_start + 900
            for asset in assets:
                base = bases.get(asset, 100.0)
                target = targets.get(asset, base + 0.01)
                ticker = f"{asset.upper()}15M-DEMO-{w:02d}-15"

                # --- contract events (every 10 seconds) ------------------
                for offset in range(0, 900, 10):
                    ts = win_start + offset
                    minutes_left = (win_end - ts) / 60.0
                    if minutes_left > 10:
                        yes_ask = 55
                    elif minutes_left > 6:
                        yes_ask = 12
                    elif minutes_left > 4:
                        yes_ask = 10
                    else:
                        yes_ask = 30
                    emit(
                        {
                            "ts": round(ts, 3),
                            "type": "market",
                            "asset": asset,
                            "ticker": ticker,
                            "event_ticker": f"{ticker}-EVENT",
                            "series_ticker": f"{asset.upper()}15M",
                            "target_price": target,
                            "yes_bid": max(0, yes_ask - 2),
                            "yes_ask": yes_ask,
                            "no_bid": max(0, 100 - yes_ask - 2),
                            "no_ask": max(0, 100 - yes_ask),
                            "open_time": win_start,
                            "close_time": win_end,
                            "volume": 1000,
                        }
                    )

                # --- price path (every 5 seconds) ------------------------
                low = target * (1 - 0.0019)     # ~0.19% below the target
                for offset in range(0, 900, 5):
                    ts = win_start + offset
                    minutes_left = (win_end - ts) / 60.0
                    if minutes_left > 9:
                        price = target * (1 + 0.0004)
                    elif minutes_left > 6:
                        # sliding down towards the low
                        frac = (9 - minutes_left) / 3.0
                        price = target * (1 + 0.0004) + (low - target * (1 + 0.0004)) * frac
                    elif minutes_left > 4:
                        # bouncing back up, still below the target
                        frac = (6 - minutes_left) / 2.0
                        price = low + (target * 0.9997 - low) * frac
                    else:
                        price = target * (1 + 0.0006)
                    price += rng.uniform(-0.0004, 0.0004) * target
                    emit(
                        {
                            "ts": round(ts, 3),
                            "type": "pyth",
                            "asset": asset,
                            "price": round(price, 4),
                        }
                    )
    return p
