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

    {"ts": 1765300000.0, "type": "pyth",   "asset": "gold", "price": 2650.5,
     "price_ts": 1765299999.8}
    {"ts": 1765300000.0, "type": "market", "asset": "gold", "ticker": "KXGOLD15M-...",
     "target_price": 2651.0, "yes_bid": 8, "yes_ask": 10, "no_bid": 90, "no_ask": 10,
     "open_time": 1765299600.0, "close_time": 1765300500.0}
    {"ts": 1765300000.0, "type": "tick",   "eval_ts": 1765299999.9,
     "w": [45.0, 60.0],
     "px": {"gold": [2650.5, 1765299999.8, 2650.4, 2649.9, 2641.0]}}

``ts`` is always the wall-clock time the line was written, so the lines of a
session file stay in the order the bot saw them.  ``price_ts`` keeps the
original publish time of a Pyth price and ``eval_ts`` keeps the timestamp the
live loop evaluated the setups at - those two are the only times the decision
logic ever looks at.

The ``tick`` line is the important one: it marks one pass of the live
evaluation loop.  A replay evaluates **only** on tick lines, so it uses the
same quotes the live bot had on screen at that moment.  Without it a replay
has to evaluate on every recorded event, which happens at the moment a price
was published - a fraction of a second earlier than the live loop ran, and
that is enough to move the entry price by several cents.

``px`` carries the prices the live bot looked at during that pass, per asset:

    "w":  [45.0, 60.0],
    "px": {"gold": [2650.5, 1765299999.8, 2650.4, 2649.9, 2641.0]}

``w`` are the look-back windows the setups measured (the dip setup reads
``bounce_window_s``, the momentum setup ``window_s``).  The row of an
asset holds

    [price, price_ts, current, past_of_window_0, past_of_window_1, ...]

``price`` is the price the setup saw, ``price_ts`` its publish time,
``current`` is the price the move is measured from and the ``past``
values are the price at the start of every window.  The recorder
samples the feed to one tick per second and the feed's own clock runs
about a second ahead of the bot's, so without ``px`` a replay would
decide on prices that are up to a second older than the ones the live
bot used - which is enough to move an alert one tick later.

``lo`` is optional and only written when a setup measures its bounce
off the low of a window (``min_bounce_from_low``):

    "lo": {"gold": {"60.0": [2641.0, 1765299999.4]}}

Tick lines without ``px`` (older recordings) still replay, they are
just less exact - and the replay says so.

``synthesize_session`` writes a small, deterministic demo session so you can
try the replay mode immediately, before you have recorded any real data.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .engine import Engine
from .indicators import PriceSeries
from .kalshi import Contract

log = logging.getLogger("k15m.replay")

#: The look-back windows the demo session reports - the ones the config
#: uses for the momentum setup (``window_s``) and the dip setup
#: (``bounce_window_s``).
WINDOWS = (45.0, 60.0)


# ------------------------------------------------------------------ record
#: The recorder rotates its file when it grows past this size (64 MB).  A
#: recording that is never rotated fills the disk of a machine that runs
#: for months - the mac13 box reached 362 MB in a few days.
RECORD_MAX_BYTES = 64 * 1024 * 1024
#: How many rotated segments are kept next to the live file.  Older ones
#: are deleted.
RECORD_MAX_BACKUPS = 3
#: The name of a rotated segment: "<file>.<YYYYmmdd-HHMMSS>".
_SEGMENT_SUFFIX = re.compile(r"\.\d{8}-\d{6}(-\d+)?$")


def record_segments(path: str | Path) -> List[Path]:
    """
    The rotated segments of a recording, oldest first.

    A rotation moves the live file aside to ``<file>.<stamp>`` and starts a
    new one, so the segments of a recording are the live file plus the
    files next to it whose name carries a rotation stamp.  The replay has
    to read all of them - otherwise the oldest part of a recording would
    be invisible and the replay would start in the middle of a session.
    """
    p = Path(path)
    segments = [p]
    parent = p.parent
    if parent.is_dir():
        for candidate in parent.glob(p.name + ".*"):
            if candidate.is_file() and _SEGMENT_SUFFIX.search(candidate.name):
                segments.append(candidate)
    # The stamp sorts chronologically; the live file has no stamp and is
    # the newest one - it comes last.
    def _stamp_of(segment: Path) -> str:
        match = _SEGMENT_SUFFIX.search(segment.name)
        return match.group(0)[1:] if match else ""

    rotated = sorted(
        (s for s in segments if s != p),
        key=_stamp_of,
    )
    return rotated + [p]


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

    A third thing keeps the *disk* usable (P1-5): the file is **rotated
    by size**.  When it grows past ``max_bytes`` it is moved aside to
    ``<file>.<stamp>`` and a new one is started; the old segments are
    replayed together with the live file (see ``record_segments``), so
    the rotation does not throw any recording away.

    Every line carries the wall-clock time it was written (``ts``).  The
    times the decision logic cares about travel next to it: ``price_ts``
    for a price, ``eval_ts`` for an evaluation pass.
    """

    #: One price tick per asset and second is enough for a replay.
    PYTH_MIN_INTERVAL_S = 1.0

    def __init__(
        self,
        path: str | Path,
        max_bytes: int = RECORD_MAX_BYTES,
        max_backups: int = RECORD_MAX_BACKUPS,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_bytes = int(max_bytes) if max_bytes and int(max_bytes) > 0 else 0
        self.max_backups = int(max_backups) if max_backups and int(max_backups) > 0 else 0
        self._fh = self.path.open("a", encoding="utf-8")
        self._count = 0
        self._last_pyth_ts: Dict[str, float] = {}
        self._last_market: Dict[str, tuple] = {}
        self._last_write_ts = 0.0

    def _rotate(self) -> None:
        """
        Move the live file aside and start a new one.

        The old file keeps its content - it is only renamed, so nothing is
        lost.  The name carries the time of the rotation, which sorts the
        segments chronologically.
        """
        try:
            self._fh.flush()
            self._fh.close()
        except OSError:
            pass
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        target = self.path.with_name(f"{self.path.name}.{stamp}")
        counter = 1
        while target.exists():
            target = self.path.with_name(f"{self.path.name}.{stamp}-{counter}")
            counter += 1
        try:
            os.replace(self.path, target)
        except OSError as exc:
            log.warning("could not rotate the recording %s: %s", self.path, exc)
        # A new file starts with the timestamps of the old one - the clock
        # must not go backwards over a rotation.
        self._fh = self.path.open("a", encoding="utf-8")
        self._prune_segments()

    def _prune_segments(self) -> None:
        """Keep only the newest ``max_backups`` segments next to the file."""
        if self.max_backups <= 0:
            return
        segments = [s for s in record_segments(self.path) if s != self.path]
        for old in segments[: max(0, len(segments) - self.max_backups)]:
            try:
                old.unlink()
            except OSError as exc:
                log.warning("could not remove the old recording %s: %s", old, exc)

    def _maybe_rotate(self) -> None:
        """Rotate when the live file grew past the limit."""
        if self.max_bytes <= 0:
            return
        try:
            size = self._fh.tell()
        except OSError:
            return
        if size >= self.max_bytes:
            self._rotate()

    def _now(self) -> float:
        """
        Wall-clock time for the next line.

        Never goes backwards, even when the system clock is nudged by NTP:
        the replay sorts the file by ``ts``, and a line that sorts in the
        wrong place would be applied at the wrong moment.
        """
        ts = time.time()
        if ts < self._last_write_ts:
            ts = self._last_write_ts
        self._last_write_ts = ts
        return ts

    def _stamp(self) -> float:
        """
        The wall-clock time of the next line, with microseconds.

        Every line of the file uses this precision.  That matters for the
        order of the lines: the replay sorts the file by ``ts``, and a tick
        marker of a pass is written *after* the quotes of that pass.  If the
        marker were rounded more coarsely than the quotes, its ``ts`` could
        sort in front of them and the replay would evaluate before it
        applied the quotes of that pass.
        """
        return round(self._now(), 6)

    def write(self, event: Dict[str, Any]) -> None:
        self._maybe_rotate()
        self._fh.write(json.dumps(event, separators=(",", ":")) + "\n")
        self._count += 1
        if self._count % 100 == 0:
            self._fh.flush()

    def flush(self) -> None:
        """
        Push the buffered lines to the file.

        The lines that carry a decision - the quote snapshots and the tick
        markers - are flushed right away.  A flush every hundred lines
        leaves up to a minute of the recording in the buffer, and the pass
        where an alert fired can be in there: a recording that stops right
        after an alert would not replay it.  The sampled price lines keep
        the hundred-line flush; they are sampled anyway and the full
        resolution is kept in ``data/price_<asset>.csv``.
        """
        try:
            self._fh.flush()
        except OSError:
            pass

    def pyth(self, asset: str, ts: float, price: float, source: Optional[str] = None) -> None:
        """
        Record one price tick.

        The event type stays "pyth" so that an old recording still replays:
        the type names the *kind* of event, not the vendor.  When the price
        came from another vendor (``source`` is given), the name of that
        source is written into the "src" field - the recording then says
        where the price came from instead of pretending it was Pyth.
        """
        ts = float(ts)
        last = self._last_pyth_ts.get(asset)
        if last is not None and (ts - last) < self.PYTH_MIN_INTERVAL_S:
            return
        self._last_pyth_ts[asset] = ts
        event = {
            "ts": self._stamp(),
            "type": "pyth",
            "asset": asset,
            "price": float(price),
            # The publish time is what the live bot puts into the price
            # series - it must survive the recording unchanged.
            "price_ts": round(ts, 6),
        }
        if source:
            event["src"] = str(source)
        self.write(event)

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
                "ts": self._stamp(),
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
        # The quote has to be on disk before the tick marker of the same
        # pass: the marker tells the replay to evaluate, and the replay
        # needs the quotes of that pass to evaluate with.
        self.flush()

    def tick(self, ts: float, prices: Optional[Dict[str, Any]] = None) -> None:
        """
        Mark one pass of the live evaluation loop.

        The live loop writes this *after* the market snapshots of the same
        pass and *after* it evaluated the setups, so a replay sees
        exactly the quotes that were on screen and exactly the prices
        the decision was made on.

        ``prices`` is the price snapshot of the same pass (see
        ``Engine.price_snapshot``).  It is what makes the replay decide on
        the same prices as the live run instead of on the one-second
        sample the recorder keeps.

        The snapshot is written as it is - ``w`` (the look-back windows),
        ``px`` (the prices per asset) and ``lo`` (the window lows) are
        fields of the tick line, not one field inside another.
        """
        # ``eval_ts`` is the clock of the replay, so it is stored exactly as
        # the live loop had it - not rounded.  Rounding it to milliseconds
        # would move the replayed "now" away from the live "now" by up to
        # half a millisecond, and rounding it to microseconds still leaves
        # half a microsecond: the alert would be stamped a fraction of a
        # microsecond off and the log throttle could fire on a different
        # pass than it did live.  A float keeps about 240 ns of resolution
        # at this magnitude, so the stamp survives the round trip.
        event: Dict[str, Any] = {
            "ts": self._stamp(),
            "type": "tick",
            "eval_ts": float(ts),
        }
        if prices:
            if "px" in prices or "w" in prices:
                if prices.get("w"):
                    event["w"] = list(prices["w"])
                if prices.get("px"):
                    event["px"] = prices["px"]
                if prices.get("lo"):
                    event["lo"] = prices["lo"]
            else:
                # A plain map of asset -> price row.
                event["px"] = prices
        self.write(event)
        # The marker is the pass the replay evaluates, and it may be the
        # pass where an alert fired: it goes to disk right away.
        self.flush()

    def close(self) -> None:
        try:
            self._fh.flush()
            self._fh.close()
        except OSError:
            pass


# ------------------------------------------------------------------ replay
def load_events(path: str | Path) -> List[Dict[str, Any]]:
    """
    Read a recorded session file into a list of events sorted by time.

    A recording that was rotated by size is spread over several files (the
    live file plus the segments next to it).  All of them are read, so a
    replay sees the whole session and not only its newest part.
    """
    events: List[Dict[str, Any]] = []
    p = Path(path)
    if not p.exists() and not [s for s in record_segments(p) if s.exists()]:
        raise FileNotFoundError(f"replay file not found: {p}")
    for segment in record_segments(p):
        if not segment.exists():
            continue
        with segment.open("r", encoding="utf-8") as fh:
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
    """
    Replays a recorded session through the engine.

    Two modes:

    * **tick mode** (a recording that contains ``tick`` markers):  the
      engine is evaluated *only* on the tick markers, with the timestamp
      the live loop used.  This reproduces the live run, because the live
      loop evaluates once per second with the quotes it had on screen at
      that moment.
    * **legacy mode** (a recording from before the tick markers existed):
      every recorded event triggers an evaluation at the event's own
      timestamp.  That is close to the live behaviour but not identical -
      the quotes can be a fraction of a second older than they were on
      screen, so the entry price of an alert can differ.

    A file that starts out legacy and gets tick markers later (a bot that
    was restarted after an upgrade) replays the old part in legacy mode
    and the new part in tick mode - the switch happens at the first tick
    marker, so nothing is lost.

    A tick marker that carries ``px`` also carries the prices the live
    bot looked at.  The replay puts them back into the price series
    before it evaluates, so the current price and the price at the start
    of every look-back window are the ones the live run used.
    """

    def __init__(self, engine: Engine, events: Iterable[Dict[str, Any]]) -> None:
        self.engine = engine
        self.events = list(events)
        self.alerts = 0
        self.fired: List[Any] = []
        #: "tick" once a tick marker was seen, "legacy" before that.
        self.mode = "legacy"
        self.evaluations = 0
        #: Evaluations that came from a recording without tick markers.
        self.legacy_evaluations = 0
        #: Tick markers that did not carry the live prices.
        self.ticks_without_prices = 0
        #: Tick markers whose prices could not be read.
        self.malformed_prices = 0
        # The prices of a tick marker are pinned into the series by the
        # driver - the engine must not freeze its own on top of them.
        self.engine.freeze_prices = False

    async def _evaluate(self, ts: float) -> None:
        """One evaluation pass - the same two calls the live loop makes."""
        result = await self.engine.tick(ts)
        if result:
            self.alerts += len(result)
            self.fired.extend(result)
        await self.engine.check_open_alerts(ts)
        self.evaluations += 1

    def _apply_prices(self, payload: Any) -> None:
        """
        Put the prices of the live run back into the price series.

        The payload of a tick marker holds, per asset, the price the
        setup saw, the price the move is measured from and the price at
        the start of every look-back window.  They are pinned into the
        series, so the replay measures exactly what the live run
        measured - down to the last digit.

        A marker without prices is a fidelity problem, not a detail: the
        replay then decides on the one-second sample in the file, which
        is up to a second older than the price the live bot used.
        """
        for series in self.engine.series.values():
            series.clear_pins()
        if not isinstance(payload, dict) or not payload.get("px"):
            self.ticks_without_prices += 1
            return

        windows: List[float] = []
        for window in payload.get("w") or []:
            try:
                windows.append(float(window))
            except (TypeError, ValueError):
                self.malformed_prices += 1
        lows = payload.get("lo") or {}

        for asset, row in (payload.get("px") or {}).items():
            if not isinstance(row, (list, tuple)) or len(row) < 3 + len(windows):
                self.malformed_prices += 1
                continue
            try:
                price = float(row[0])
                price_ts = float(row[1])
                current = None if row[2] is None else float(row[2])
                pasts = [
                    None if past is None else float(past)
                    for past in row[3: 3 + len(windows)]
                ]
            except (TypeError, ValueError):
                self.malformed_prices += 1
                continue
            series = self.engine.series.get(asset)
            if series is None:
                series = PriceSeries()
                self.engine.series[asset] = series
            series.set_override(price_ts, price)
            for window, past in zip(windows, pasts):
                series.set_window_inputs(window, current, past)
            for window, low in (lows.get(asset) or {}).items():
                try:
                    series.set_window_low(float(window), float(low[0]), float(low[1]))
                except (TypeError, ValueError, IndexError, KeyError):
                    self.malformed_prices += 1

    async def run(self) -> List[Any]:
        tick_mode = False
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
                # The live bot puts the *publish* time into the price
                # series; ``price_ts`` carries it, older files only have
                # the timestamp of the line itself.
                series.add(float(event.get("price_ts", ts)), float(price))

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

            elif kind == "tick":
                # The evaluation point of the live loop.
                tick_mode = True
                self.mode = "tick"
                self._apply_prices(event)
                await self._evaluate(float(event.get("eval_ts", ts)))
                continue

            if not tick_mode:
                # Legacy recording: evaluate on every event.
                self.legacy_evaluations += 1
                await self._evaluate(ts)
        return self.fired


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

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    #: The newest price of every asset and the low since the last tick.
    cur_price: Dict[str, tuple] = {}
    #: The price path of every asset - the tick payload needs the price
    #: at the start of every look-back window.
    history: Dict[str, List[tuple]] = {}
    with p.open("w", encoding="utf-8") as fh:
        def emit(event: Dict[str, Any]) -> None:
            fh.write(json.dumps(event, separators=(",", ":")) + "\n")

        for w in range(windows):
            win_start = start_ts + w * 900
            win_end = win_start + 900
            # One noise stream per asset keeps the demo deterministic no
            # matter in which order the events end up in the file.
            rngs = {a: random.Random(f"{seed}-{a}-{w}") for a in assets}

            for offset in range(0, 900):
                ts = win_start + offset
                for asset in assets:
                    base = bases.get(asset, 100.0)
                    target = targets.get(asset, base + 0.01)
                    ticker = f"{asset.upper()}15M-DEMO-{w:02d}-15"
                    minutes_left = (win_end - ts) / 60.0

                    # --- quote snapshot (every 10 seconds) --------------
                    if offset % 10 == 0:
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
                                "ts": round(ts, 6),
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

                    # --- price path (every 5 seconds) --------------------
                    if offset % 5 == 0:
                        low = target * (1 - 0.0019)     # ~0.19% below the target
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
                        price += rngs[asset].uniform(-0.0004, 0.0004) * target
                        emit(
                            {
                                "ts": round(ts, 6),
                                "type": "pyth",
                                "asset": asset,
                                "price": round(price, 4),
                                "price_ts": round(ts, 6),
                            }
                        )
                        # Remember it for the tick payload below: the live
                        # loop reports the price it has on screen and the
                        # price at the start of every look-back window.
                        cur_price[asset] = (ts, price)
                        history.setdefault(asset, []).append((ts, price))

                # --- the evaluation point of the live loop ---------
                # One tick per second for all assets, written after the
                # quotes and prices of that second - exactly like the
                # live loop does it.  The payload carries the prices the
                # live bot would have on screen right now: the price it
                # sees, the price the move is measured from and the price
                # at the start of every look-back window.
                px: Dict[str, Any] = {}
                lo: Dict[str, Any] = {}
                for asset in assets:
                    if asset not in cur_price:
                        continue
                    price_ts, price = cur_price[asset]
                    points = history.get(asset, [])
                    row: List[Any] = [round(price, 6), round(price_ts, 6), round(price, 6)]
                    for window in WINDOWS:
                        past = None
                        for point_ts, point_price in points:
                            if point_ts <= ts - window:
                                past = (point_price, point_ts)
                        row.append(None if past is None else round(past[0], 6))
                    px[asset] = row
                    # The low of the last minute - only needed when a setup
                    # measures its bounce off the low of a window.
                    low = None
                    for point_ts, point_price in points:
                        if point_ts < ts - max(WINDOWS):
                            continue
                        if low is None or point_price < low[0]:
                            low = (point_price, point_ts)
                    if low is not None:
                        lo[asset] = {str(max(WINDOWS)): [round(low[0], 6), round(low[1], 6)]}
                emit(
                    {
                        "ts": round(ts, 6),
                        "type": "tick",
                        "eval_ts": ts,
                        "w": list(WINDOWS),
                        "px": px,
                        "lo": lo,
                    }
                )
    return p
