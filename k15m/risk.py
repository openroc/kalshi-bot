"""
Risk control for the alert book (P0-4).

The bot does not trade: it advises.  But "advising a trade that a live
account would not be allowed to take" is exactly the gap between a paper
book and a real one, so the risk layer lives here and is consulted *before*
an alert is sent.

Every limit is off until it is given a number
----------------------------------------------
A limit of ``0`` or a missing key means "no limit".  The configuration in
``config.yaml`` therefore ships with every limit at 0 and the bot behaves
exactly as it did before this module existed.  Turning a limit on is a
deliberate act with a number that was thought about - never a side effect of
a code change.

The limits
----------
``max_trade_cents``
    The biggest stake one alert may risk (the entry price of one contract).
``max_open_exposure_cents``
    The biggest open exposure per asset: the sum of the entry prices of the
    alerts of that asset that are still open.  The rule is the one the engine
    has used all along - the *first* alert of an asset always goes through,
    the cap limits the additional ones, so a single position can never be
    blocked by its own size.
``max_total_exposure_cents``
    The biggest open exposure over all assets.  Unlike the per asset cap this
    one is absolute: a position that would push the book over the limit is
    not advised.
``max_daily_loss_cents``
    The daily circuit breaker: when the realized P/L of the day is at or
    below ``-max_daily_loss_cents``, no further alert is advised.
``max_daily_alerts``
    The biggest number of alerts of one day.

What a limit is checked against
--------------------------------
The exposure is the *stake* of the open positions - what it would cost to
open all of them at once.  The daily P/L is the realized P/L of the alerts
that have been closed.  The day is the local calendar day of the bot.

Which day a P/L belongs to
---------------------------
The realized P/L of an alert is booked on the day the *alert* fired, not on
the day the position was closed.  The journal does not record when a position
was closed, so after a restart the day of the alert is the only day that can
still be known - booking it on the closing day would make the live path and
the seeded path disagree at midnight, and a limit that changes its mind
depending on whether the bot happened to restart is not a limit.  The cost of
that rule is small: a contract that is alerted at 23:59 and settles at 00:05
is counted on the day before.

Honesty about the timing
------------------------
The journal records when an alert fired and what it ended up being, but not
when it was closed.  A take profit therefore closes at the expiry in the
replay, which keeps the position open longer than it really was - the replay
is on the conservative side, never the flattering one.

The **P/L** of an alert is booked on the day the alert fired, in the replay as
well as in the bot: the release of the stake happens at the close, the
booking of the P/L happens on the day the risk was taken.  A replay that
booked the P/L at the close would move an alert of 23:59 into the next day
and would disagree with the bot it replays - and the daily loss limit would
then trip on a day the bot never lost money on.
"""

from __future__ import annotations

import argparse
import heapq
import sys
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

#: A limit that is not set.
NO_LIMIT = None


def _int(value: Any) -> Optional[int]:
    """A positive integer out of a configuration value; None when it is off."""
    if value is None:
        return None
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


@dataclass(frozen=True)
class RiskLimits:
    """
    The limits of one account.

    Every limit is ``None`` when it is off.
    """

    max_trade_cents: Optional[int] = None
    max_open_exposure_cents: Optional[int] = None
    max_total_exposure_cents: Optional[int] = None
    max_daily_loss_cents: Optional[int] = None
    max_daily_alerts: Optional[int] = None
    contracts_per_alert: int = 1

    @property
    def enabled(self) -> bool:
        """Is any limit on at all?"""
        return any(
            limit is not None
            for limit in (
                self.max_trade_cents,
                self.max_open_exposure_cents,
                self.max_total_exposure_cents,
                self.max_daily_loss_cents,
                self.max_daily_alerts,
            )
        )

    @classmethod
    def from_config(cls, risk_config: Optional[Dict[str, Any]]) -> "RiskLimits":
        """
        The limits of the ``risk`` section of the configuration.

        The keys are the ones the engine already used (``max_open_exposure_cents``)
        plus the ones this module adds.  A missing key and a zero mean the
        same thing: the limit is off.
        """
        config = risk_config or {}
        contracts = config.get("contracts_per_alert", 1)
        try:
            contracts = max(1, int(contracts))
        except (TypeError, ValueError):
            contracts = 1
        return cls(
            max_trade_cents=_int(config.get("max_trade_cents", 0)),
            max_open_exposure_cents=_int(config.get("max_open_exposure_cents", 0)),
            max_total_exposure_cents=_int(config.get("max_total_exposure_cents", 0)),
            max_daily_loss_cents=_int(config.get("max_daily_loss_cents", 0)),
            max_daily_alerts=_int(config.get("max_daily_alerts", 0)),
            contracts_per_alert=contracts,
        )

    def describe(self) -> List[str]:
        """One line per limit - what is on and what is off."""
        rows = (
            ("max_trade_cents", self.max_trade_cents),
            ("max_open_exposure_cents", self.max_open_exposure_cents),
            ("max_total_exposure_cents", self.max_total_exposure_cents),
            ("max_daily_loss_cents", self.max_daily_loss_cents),
            ("max_daily_alerts", self.max_daily_alerts),
        )
        return [
            f"  {name:28} {'off' if limit is None else str(limit) + 'c'}"
            for name, limit in rows
        ]


@dataclass(frozen=True)
class Decision:
    """The answer of the risk layer: may this alert be advised?"""

    allowed: bool
    reason: str = ""
    limit: str = ""

    def __bool__(self) -> bool:  # pragma: no cover - convenience
        return self.allowed


def _day_key(ts: Optional[float] = None) -> str:
    """The local calendar day of a timestamp."""
    return time.strftime("%Y-%m-%d", time.localtime(ts if ts is not None else time.time()))


class RiskBook:
    """
    The running state the limits are checked against.

    The book owns the two things that cannot be read from the engine's open
    positions: the realized P/L of the day and the number of alerts of the
    day.  Both are seeded from the journal, so a restart cannot reset a
    limit.

    The open positions are *not* a second ledger here: the engine owns them
    (it knows which alerts are open and which have been closed) and hands the
    exposure to :meth:`decide`.  One exposure, one truth - two books would
    drift apart the first time an alert is closed in one place only.
    """

    def __init__(self, limits: Optional[RiskLimits] = None) -> None:
        self.limits = limits or RiskLimits()
        self._open: Dict[str, int] = {}            # asset -> open stake
        self._daily_alerts: Dict[str, int] = {}    # day -> number of alerts
        self._daily_pnl: Dict[str, int] = {}       # day -> realized P/L in cents

    # ------------------------------------------------------------- the state
    def note_alert(self, ts: Optional[float] = None) -> None:
        """One alert was advised.  Counted for the daily alert limit."""
        day = _day_key(ts)
        self._daily_alerts[day] = self._daily_alerts.get(day, 0) + 1

    def note_open(
        self,
        asset: str,
        stake_cents: int,
        ts: Optional[float] = None,
        count_alert: bool = True,
    ) -> None:
        """An alert fired: it opens a position of that size."""
        stake = int(stake_cents)
        self._open[asset] = self._open.get(asset, 0) + stake
        if count_alert:
            self.note_alert(ts)

    def note_close(self, asset: str, stake_cents: int) -> None:
        """An alert closed: its stake is released."""
        stake = int(stake_cents)
        left = self._open.get(asset, 0) - stake
        if left > 0:
            self._open[asset] = left
        else:
            self._open.pop(asset, None)

    def note_pnl(self, pnl_cents: float, ts: Optional[float] = None) -> None:
        """An alert closed: its realized P/L is booked."""
        day = _day_key(ts)
        self._daily_pnl[day] = self._daily_pnl.get(day, 0) + int(round(pnl_cents))

    def open_exposure(self, asset: str) -> int:
        """The open stake of one asset."""
        return self._open.get(asset, 0)

    def total_exposure(self) -> int:
        """The open stake over all assets."""
        return sum(self._open.values())

    def daily_alerts(self, ts: Optional[float] = None) -> int:
        return self._daily_alerts.get(_day_key(ts), 0)

    def daily_pnl(self, ts: Optional[float] = None) -> int:
        return self._daily_pnl.get(_day_key(ts), 0)

    # ---------------------------------------------------------- the decision
    def decide(
        self,
        asset: str,
        stake_cents: int,
        ts: Optional[float] = None,
        open_exposure: Optional[int] = None,
        total_exposure: Optional[int] = None,
    ) -> Decision:
        """
        May an alert of that size be advised?

        The order of the checks is the order in which a trader would think
        about them: is the day already lost, has the day already had enough
        alerts, is the single trade too big, would the asset or the whole
        book be over its limit.

        The exposure is a *parameter*, not a second ledger: the engine owns
        the open positions and hands the numbers in, so there is exactly one
        exposure in the system.  Without the parameters the book falls back
        to its own counters (the replay uses that).
        """
        limits = self.limits
        if not limits.enabled:
            return Decision(True)
        stake = int(stake_cents)
        exposure = self.open_exposure(asset) if open_exposure is None else int(open_exposure)
        total = self.total_exposure() if total_exposure is None else int(total_exposure)

        if limits.max_daily_loss_cents is not None:
            pnl = self.daily_pnl(ts)
            if pnl <= -limits.max_daily_loss_cents:
                return Decision(
                    False,
                    f"daily loss limit: the day is at {pnl}c, the limit is "
                    f"-{limits.max_daily_loss_cents}c",
                    "max_daily_loss_cents",
                )

        if limits.max_daily_alerts is not None:
            count = self.daily_alerts(ts)
            if count >= limits.max_daily_alerts:
                return Decision(
                    False,
                    f"daily alert limit: {count} alert(s) today, the limit is "
                    f"{limits.max_daily_alerts}",
                    "max_daily_alerts",
                )

        if limits.max_trade_cents is not None and stake > limits.max_trade_cents:
            return Decision(
                False,
                f"trade size {stake}c is over the limit of {limits.max_trade_cents}c",
                "max_trade_cents",
            )

        if limits.max_open_exposure_cents is not None:
            if exposure > 0 and exposure + stake > limits.max_open_exposure_cents:
                return Decision(
                    False,
                    f"open exposure of {asset} {exposure}c + {stake}c is over the "
                    f"limit of {limits.max_open_exposure_cents}c",
                    "max_open_exposure_cents",
                )

        if limits.max_total_exposure_cents is not None:
            if total + stake > limits.max_total_exposure_cents:
                return Decision(
                    False,
                    f"open exposure {total}c + {stake}c is over the total limit "
                    f"of {limits.max_total_exposure_cents}c",
                    "max_total_exposure_cents",
                )

        return Decision(True)

    # ------------------------------------------------------------- the seeding
    def seed_realized_pnl(self, rows: Sequence[Dict[str, str]]) -> None:
        """
        Book the realized P/L of the journal without touching the positions.

        This is what a restart needs: the P/L of the day has to survive the
        restart, because a daily loss limit that can be reset by restarting
        the bot is not a limit.  The open positions are *not* seeded here -
        the alerts that are still open are re-adopted one by one and each of
        them opens its position again.
        """
        for row in rows:
            outcome = str(row.get("outcome", "") or "").strip().lower()
            if outcome not in ("tp", "win", "loss"):
                continue
            pnl = _row_float(row.get("pnl_cents"))
            if pnl is None:
                continue
            self.note_pnl(pnl, _row_ts(row))

    def seed_from_rows(
        self,
        rows: Sequence[Dict[str, str]],
        include_open_positions: bool = True,
    ) -> None:
        """
        Rebuild the state of the book from the journal.

        Called after a restart: the positions that are still open, the P/L
        that was already realized and the alerts of the day are in the
        journal, and a limit must not be reset by restarting the bot.

        Every row of the journal is one alert, so every row counts towards
        the daily alert limit - whether it is still open or already closed.
        The stake of an open row stays open until the row is closed.

        ``include_open_positions=False`` books the counters of the rows
        *without* opening a position for them.  That is what the rows of an
        archived run need: the archive took them away from the bot, so the
        bot will never settle them - booking their stake would be a phantom
        exposure that blocks new alerts for a position nobody holds.
        """
        for row in rows:
            asset = str(row.get("asset", "") or "")
            stake = _row_int(row.get("entry_ask_cents"))
            ts = _row_ts(row)
            self.note_alert(ts)
            outcome = str(row.get("outcome", "") or "").strip().lower()
            if outcome in ("tp", "win", "loss"):
                # A closed alert: its P/L counts, its stake does not.
                pnl = _row_float(row.get("pnl_cents"))
                if pnl is not None:
                    self.note_pnl(pnl, ts)
                continue
            if stake is None or not include_open_positions:
                continue
            self.note_open(asset, stake, ts, count_alert=False)


# ------------------------------------------------------------------- helpers

def _row_int(value: Any) -> Optional[int]:
    try:
        text = str(value or "").strip()
        if not text:
            return None
        return int(round(float(text)))
    except (TypeError, ValueError):
        return None


def _row_float(value: Any) -> Optional[float]:
    try:
        text = str(value or "").strip()
        if not text:
            return None
        return float(text)
    except (TypeError, ValueError):
        return None


def _row_ts(row: Dict[str, str]) -> Optional[float]:
    """The alert time of a journal row."""
    from .report import parse_ts

    ts = parse_ts(row.get("alert_ts"))
    if ts is None:
        ts = parse_ts(row.get("alert_ts_iso"))
    return ts


def _close_ts(row: Dict[str, str], alert_ts: Optional[float]) -> Optional[float]:
    """
    When the position of a row closed.

    The journal does not record it.  The contract closes ``minutes_left``
    minutes after the alert, so that is the moment the position is released.
    For a take profit that is later than the truth - the exit happened
    before the close - which keeps the replay on the conservative side.
    """
    minutes = _row_float(row.get("minutes_left"))
    if alert_ts is None:
        return None
    if minutes is None:
        return alert_ts
    return alert_ts + minutes * 60.0


# -------------------------------------------------------------------- replay

def replay(
    rows: Sequence[Dict[str, str]],
    limits: Optional[RiskLimits] = None,
) -> Dict[str, Any]:
    """
    What would the limits have done to this journal?

    The journal is replayed in the order the alerts fired: a position is
    opened when its alert fires and released when its contract closes.  The
    P/L is booked on the day the alert fired - the same rule the bot and the
    seeding use - so the replay and the bot agree on every day.  An alert
    that a limit would have blocked is counted and not opened.

    The result is what the limits would have cost or saved on this sample -
    it is a measurement of the limits, not a claim about the future.
    """
    limits = limits or RiskLimits()
    book = RiskBook(limits)
    ordered = sorted(
        (row for row in rows if _row_ts(row) is not None),
        key=lambda row: _row_ts(row) or 0.0,
    )

    blocked: List[Dict[str, Any]] = []
    blocked_by: Dict[str, int] = {}
    allowed = 0
    closing: List[Tuple[float, int, str, int, Optional[float], float]] = []
    counter = 0

    def close_due(now: float) -> None:
        while closing and closing[0][0] <= now:
            _close_ts_value, _seq, asset, stake, pnl, alert_ts = heapq.heappop(closing)
            book.note_close(asset, stake)
            if pnl is not None:
                # The P/L belongs to the day the *alert* fired - the same rule
                # the engine and the seeding use.  The position is released at
                # the close, but the P/L is booked on the day the risk was
                # taken; booking it at the close would move an alert of 23:59
                # into the next day and would make the replay disagree with
                # the bot it replays.
                book.note_pnl(pnl, alert_ts)

    for row in ordered:
        ts = _row_ts(row) or 0.0
        close_due(ts)
        asset = str(row.get("asset", "") or "")
        stake = _row_int(row.get("entry_ask_cents")) or 0
        decision = book.decide(asset, stake, ts)
        if not decision.allowed:
            blocked.append(
                {
                    "alert_ts_iso": str(row.get("alert_ts_iso", "") or ""),
                    "asset": asset,
                    "setup": str(row.get("setup", "") or ""),
                    "ticker": str(row.get("ticker", "") or ""),
                    "entry_ask_cents": stake,
                    "limit": decision.limit,
                    "reason": decision.reason,
                }
            )
            blocked_by[decision.limit] = blocked_by.get(decision.limit, 0) + 1
            continue
        allowed += 1
        book.note_open(asset, stake, ts)
        counter += 1
        pnl = _row_float(row.get("pnl_cents"))
        heapq.heappush(
            closing,
            (_close_ts(row, ts) or ts, counter, asset, stake, pnl, ts),
        )

    close_due(float("inf"))

    return {
        "alerts": len(ordered),
        "allowed": allowed,
        "blocked": len(blocked),
        "blocked_by_limit": blocked_by,
        "blocked_alerts": blocked,
        "limits": limits,
        "enabled": limits.enabled,
        "open_at_end_cents": book.total_exposure(),
        "daily_pnl_cents": dict(book._daily_pnl),
        "daily_alerts": dict(book._daily_alerts),
    }


def format_replay(result: Dict[str, Any]) -> List[str]:
    """The replay as a text block."""
    limits: RiskLimits = result["limits"]
    lines = [
        "== Risk replay (what the limits would have done) ==",
        f"alerts in the journal : {result['alerts']}",
        f"advised              : {result['allowed']}",
        f"blocked by a limit   : {result['blocked']}",
    ]
    if not limits.enabled:
        lines.append("")
        lines.append("No limit is on, so nothing is blocked.  The limits are:")
        lines.extend(limits.describe())
        return lines
    lines.append("")
    lines.append("the limits:")
    lines.extend(limits.describe())
    if result["blocked_by_limit"]:
        lines.append("")
        lines.append("blocked by:")
        for name, count in sorted(result["blocked_by_limit"].items()):
            lines.append(f"  {name:28} {count}")
    if result["blocked_alerts"]:
        lines.append("")
        lines.append(f"{'TIME':19} {'ASSET/SETUP':16} {'ENTRY':>5}  REASON")
        for entry in result["blocked_alerts"][:50]:
            lines.append(
                f"{entry['alert_ts_iso'][:19]:19} "
                f"{entry['asset'] + '/' + entry['setup']:16} "
                f"{entry['entry_ask_cents']:4}c  {entry['reason']}"
            )
    return lines


# ---------------------------------------------------------------------- cli

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Show what the risk limits would have done to an alert journal (read only)."
    )
    parser.add_argument("--logbook", default="logs/alerts.csv",
                        help="path of the CSV alert journal (default: logs/alerts.csv)")
    parser.add_argument("--config", default="config.yaml",
                        help="path of the config file (default: config.yaml)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = parser.parse_args(argv)

    from .config import Config
    from .report import read_rows

    rows = read_rows(args.logbook)
    if not rows:
        print(f"No rows in {args.logbook} - nothing to replay.")
        return 0

    config = Config.load(args.config, settings=None)
    limits = RiskLimits.from_config(config.get("risk", {}) or {})
    result = replay(rows, limits)

    if args.json:
        import json

        payload = dict(result)
        payload["limits"] = {
            "max_trade_cents": limits.max_trade_cents,
            "max_open_exposure_cents": limits.max_open_exposure_cents,
            "max_total_exposure_cents": limits.max_total_exposure_cents,
            "max_daily_loss_cents": limits.max_daily_loss_cents,
            "max_daily_alerts": limits.max_daily_alerts,
        }
        print(json.dumps(payload, indent=2, default=str))
        return 0

    for line in format_replay(result):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
