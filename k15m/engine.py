"""
The alert engine.

This module owns the *decision logic* and is completely free of I/O, so the
same code path runs in three situations:

    live mode      real Pyth + Kalshi feeds
    paper mode     live feeds, but alerts are only printed/journaled
    replay mode    a recorded feed file, no network at all

The engine never talks to a trading endpoint.  It only reads prices/odds and
sends Telegram messages.

Per evaluation tick (default: every second) the engine:

    1. checks the global pause flag and the trading-hours window
    2. checks feed health (stale/disconnected -> one Telegram health message)
    3. evaluates every enabled setup for every asset
    4. applies the enabled filters (all of them must agree)
    5. applies cooldowns (one alert per setup per contract window)
    6. sends the Telegram alert and journals it to the CSV log
    7. watches open alerts for their take-profit level and settlement
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from .config import Config
from .depth import parse_orderbook
from .filters import FilterInputs, evaluate_all
from .indicators import PriceSeries, correlation, trend_from_bars
from .kalshi import Contract, parse_contract
from .logbook import (
    OFFICIAL_RESULT_NOTE,
    OFFICIAL_SETTLEMENT_MARKER,
    SETTLEMENT_SOURCE_BOT,
    SETTLEMENT_SOURCE_OFFICIAL,
    SETTLEMENT_SOURCE_TP_EXIT,
    Logbook,
    settlement_source_marker,
)
from .node import node_tag
from .reclaim import alert_fields, official_outcome, ticker_close_time, unsettled_rows
from .risk import RiskBook, RiskLimits
from .settlement import (
    close_guard_reason,
    exit_rejection_warning,
    reference_note,
    rule_for_asset,
    window_problem,
)
from .settings_store import SETTING_ALIASES
from .setups import EVALUATORS, MAX_PAYOUT_CENTS, Candidate, OddsHistory, SetupContext

log = logging.getLogger("k15m.engine")

SETUP_LABELS = {
    "dip": "Setup A - Dip Reversal",
    "momentum": "Setup B - Momentum Scalp",
    "fade": "Setup C - Overreaction Fade",
}

# How long a claimed alert waits for Kalshi to finalize its market before
# the bot settles it with its own reading of the price (and says so in the
# journal notes).  Kalshi finalizes a 15 minute contract within a couple of
# minutes, so the grace period is only a safety net.
CLAIM_OFFICIAL_GRACE_S = 600.0

# How long the depth capture waits for the order book.  The capture runs in
# the background and must never hold up an alert, so it gets its own, short
# deadline.
DEPTH_TIMEOUT_S = 5.0

# Feed errors that will NOT fix themselves: a missing API key or a feed
# the key is not entitled to.  Everything else (a websocket that was
# rate limited while nine feeds connect at once, a timeout, a dropped
# connection) is transient and clears within seconds - those must not
# break the startup grace period, otherwise every restart produces a
# health alert about a feed that is already back up.
PERMANENT_FEED_ERRORS = (
    "api key",
    "api_key",
    "not entitled",
    "entitlement",
    "subscription rejected",
)


def is_permanent_feed_error(reason: Optional[str]) -> bool:
    """True when the reason will not fix itself."""
    if not reason:
        return False
    lowered = str(reason).lower()
    return any(marker in lowered for marker in PERMANENT_FEED_ERRORS)

# parameter name -> friendly alias (reverse of settings_store.SETTING_ALIASES)
_PARAM_TO_ALIAS: Dict[Tuple[str, str], str] = {
    (setup, param): alias for alias, (setup, param) in SETTING_ALIASES.items()
}


def _cents(value: Optional[int]) -> str:
    """'43c' for a price in cents, '-' when there is no quote."""
    return "-" if value is None else f"{int(value)}c"


def _hhmm(text: str) -> int:
    """'23:59' -> 1439 minutes after midnight."""
    try:
        hours, minutes = str(text).split(":")
        return int(hours) * 60 + int(minutes)
    except Exception:  # noqa: BLE001
        return 0


def _alert_ts_of(row: Dict[str, str]) -> Optional[float]:
    """
    When the alert of a journal row fired.

    The realized P/L of an alert belongs to the day the alert fired: the
    journal does not record when a position was closed, so the day of the
    alert is the only day that survives a restart.
    """
    from .report import parse_ts

    ts = parse_ts(row.get("alert_ts"))
    if ts is None:
        ts = parse_ts(row.get("alert_ts_iso"))
    return ts


def _with_source_marker(notes: Any, source: str) -> str:
    """
    Append the settlement source of a row to its notes (P1-3).

    The journal keeps its 21 columns, so the source travels as a ``src=``
    token inside the notes.  The token is appended, never put in front: the
    notes are read by the reporting code and the old markers have to stay
    where they are.
    """
    marker = settlement_source_marker(source)
    if not marker:
        return str(notes or "")
    text = str(notes or "").strip()
    if marker in text:
        return text
    return f"{text}; {marker}" if text else marker


@dataclass
class ActiveAlert:
    """An alert we sent and are still watching (TP / settlement)."""

    key: str
    asset: str
    setup: str
    ticker: str
    direction: str
    entry_ask: int
    max_entry: int
    tp_cents: int
    tp_target: Optional[int]
    target_price: Optional[float]
    close_time: float
    alerted_ts: float
    minutes_left: Optional[float] = None
    tp_hit: bool = False
    settled: bool = False
    outcome: str = ""
    pnl_cents: Optional[float] = None
    notes: str = ""
    # True when the alert was re-adopted from the journal instead of fired
    # by this process (see ``Engine.claim_open_alerts``).
    claimed: bool = False
    # True once the advisory exit note was sent for this alert (the stop
    # level is advisory, so it is announced once and then left alone).
    stop_warned: bool = False


class Engine:
    """
    Stateless-with-respect-to-the-network alert engine.

    Feeds are injected so the engine can be tested offline.  ``contracts`` and
    ``series`` are plain dictionaries the owner of the engine keeps up to date
    (live mode refreshes them from the Kalshi/Pyth clients, replay mode
    fills them from a recorded file).
    """

    def __init__(
        self,
        config: Config,
        settings=None,
        telegram=None,
        logbook: Optional[Logbook] = None,
        contracts: Optional[Dict[str, Contract]] = None,
        series: Optional[Dict[str, PriceSeries]] = None,
        macro: Optional[Dict[str, Any]] = None,
        feeds: Optional[Dict[str, Any]] = None,
        kalshi_client: Optional[Any] = None,
        dry_run: bool = False,
        clock=time.time,
        depth_recorder: Optional[Any] = None,
        archived_rows: Optional[Sequence[Dict[str, str]]] = None,
        node_id: str = "",
        alert_enabled: bool = True,
        official_client: Optional[Any] = None,
        dedup: Optional[Any] = None,
    ) -> None:
        self.config = config
        self.settings = settings
        # The config resolves runtime overrides through its own store, so make
        # sure both point at the same object.
        if settings is not None:
            config.settings = settings
        self.telegram = telegram
        self.logbook = logbook
        # The rows of the run that was archived when this process started
        # (see ``k15m.archive``).  They are gone from the journal, so without
        # them a restart would reset the counters of the day - and a daily
        # loss limit that a restart resets is not a limit.
        self._archived_rows: List[Dict[str, str]] = list(archived_rows or [])
        self.contracts: Dict[str, Contract] = contracts if contracts is not None else {}
        # Every contract we have seen, so an alert can still be settled after
        # the bot has rolled over to the next 15-minute window.
        self._contract_by_ticker: Dict[str, Contract] = {}
        self.series: Dict[str, PriceSeries] = series if series is not None else {}
        self.macro: Dict[str, Any] = macro or {}
        self.feeds: Dict[str, Any] = feeds if feeds is not None else {}
        self.dry_run = dry_run
        self.clock = clock
        # Which machine is this (P1-6)?  The identity travels into the
        # alert text and into the notes of the journal row, so a trader
        # can tell which box fired a signal - and so that two boxes do
        # not look like one.
        self.node_id = node_id or ""
        # A machine that is told to stay quiet records everything but
        # sends nothing, so the second box does not double every signal.
        self.alert_enabled = bool(alert_enabled)
        # The shared place that says whether the other box already alerted
        # for this contract (P1-6).  ``None`` = there is none: the bot
        # behaves exactly as before.
        self.dedup = dedup
        # Live mode freezes the prices of a pass before it evaluates the
        # setups, so the recording holds exactly the numbers the decision
        # was made on.  A replay gets those numbers from the tick marker
        # instead and must not freeze its own.
        self.freeze_prices = True

        # Odds history per asset (used by the momentum setup).
        self.odds: Dict[str, OddsHistory] = {
            name: OddsHistory(window_s=600.0) for name in config.asset_names
        }
        # Cooldown bookkeeping.
        self._fired_at: Dict[str, float] = {}          # asset|setup|ticker -> ts
        self._asset_last_alert: Dict[str, float] = {}  # asset -> ts
        self._asset_alert_times: Dict[str, List[float]] = {}
        # Alerts per 15-minute window (the guard against an alert burst).
        # The counter only lives in memory, so it is seeded from the
        # journal at startup: a restart in the middle of a busy window
        # must not hand out a fresh allowance.
        self._window_alerts: Dict[int, int] = {}       # window bucket -> count
        self._seed_window_counter()
        # The risk layer (P0-4).  Every limit is off until config.yaml gives
        # it a number, so this changes nothing until it is asked to.
        self._risk = RiskBook(RiskLimits.from_config(config.get("risk", {}) or {}))
        self._seed_risk_state()
        # The alert quota and the contract window have to be the same
        # length, otherwise the quota does not line up with the contract
        # quarters (P2-1).
        self._check_window_alignment()
        # Health messages are rate limited so a dead feed does not spam us.
        self._health_state: Dict[str, str] = {}
        self._health_last: Dict[str, float] = {}
        # Live mode attaches the Kalshi client: when it is attached we also
        # watch the market feed (a dead Kalshi feed means no alerts at all).
        self.kalshi_attached = False
        self.kalshi_error: Optional[str] = None
        # Per asset: why Kalshi has no contract for us right now ("Kalshi
        # lists no window for KXGOLD15M right now", "API error: ...").
        self.kalshi_status: Dict[str, str] = {}
        self._contract_missing_since: Dict[str, float] = {}
        # Open alerts, keyed like _fired_at.
        self._active: Dict[str, ActiveAlert] = {}
        # Why the bot is silent.  Per asset a note ("no contract yet") and
        # per setup the reason the setup did not fire.  The log prints a
        # summary of these, so "nothing happened" can be told apart from
        # "it cannot happen right now".
        self._watch_notes: Dict[str, str] = {}         # asset -> note
        self._watch_reasons: Dict[str, Dict[str, str]] = {}  # asset -> setup -> reason
        self._watch_logged_at: float = 0.0
        # The Kalshi client, used to look up the official settlement of the
        # alerts a previous process left open (read only, never trading).
        self.kalshi_client = kalshi_client
        # Market payloads of the claimed alerts, with the time they were
        # fetched - the client must not be hammered with one request per
        # alert per second.
        self._market_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        # Tickers whose market could not be read (warned about once).
        self._market_failed: set = set()
        # Alerts that expired but that Kalshi has not finalized yet: they
        # are retried until the official result shows up.
        self._claimed_pending: Dict[str, Dict[str, str]] = {}
        # Quotes of the claimed alerts, kept in their own contract copies.
        # They must never share an object with the live contracts: the
        # websocket feed updates those in place, and a REST snapshot of a
        # claimed alert would overwrite the fresh prices of a live alert.
        self._claim_contracts: Dict[str, Contract] = {}
        # The prices of the last evaluation pass - the payload a tick
        # marker carries (see ``price_snapshot``).
        self._snapshot: Dict[str, Any] = {"w": [], "px": {}}
        # The depth of the book (P0-1).  The recorder is optional and off
        # until the configuration asks for it: the depth is a measurement, it
        # never changes an alert and it never writes to the journal.
        self._depth = depth_recorder
        self._depth_tasks: set = set()
        # The official reference sources (CF Benchmarks / Pyth, served by
        # Kalshi itself).  They are off until the configuration asks for
        # them, and they only *read*: a reference never decides an
        # outcome, it is written into the notes of the journal row so
        # that Kalshi's own settlement and the official source can be
        # compared afterwards (P0-2).
        self.official = official_client

    # =================================================================
    # helpers
    # =================================================================
    @property
    def assets(self) -> List[str]:
        return self.config.asset_names

    def paused(self) -> bool:
        return bool(self.settings.paused) if self.settings else False

    def effective_settings(self, asset: str, setup: str) -> Dict[str, Any]:
        """
        Setup parameters with any runtime (Telegram) override applied.

        ``/set gold max_entry 12`` changes ``dip.max_entry_cents`` without
        touching config.yaml.
        """
        base = self.config.setup_cfg(asset, setup)
        out: Dict[str, Any] = dict(base)
        for param, value in base.items():
            alias = _PARAM_TO_ALIAS.get((setup, param))
            if alias:
                override = self.config.setting(asset, alias)
                if override is not None:
                    out[param] = override
        return out

    def asset_label(self, asset: str) -> str:
        return str(self.config.asset(asset).get("label", asset.upper()))

    def set_contract(self, asset: str, contract: Optional[Contract]) -> None:
        """
        Point the engine at the contract that is live for this asset.

        Old contracts are kept so their alerts can still be settled after the
        rollover to the next window.
        """
        if contract is None:
            return
        self.contracts[asset] = contract
        self._contract_by_ticker[contract.ticker] = contract
        self._contract_missing_since.pop(asset, None)

    def contract_by_ticker(self, ticker: str) -> Optional[Contract]:
        """A contract we already know about (used to update it in place)."""
        return self._contract_by_ticker.get(ticker)

    def in_trading_hours(self, asset: str, now: float) -> bool:
        """True when the asset's trading window is open."""
        cfg = self.config.asset(asset).get("trading_hours") or self.config.get("trading_hours") or {}
        windows = cfg.get("windows") or []
        if not windows:
            return True
        try:
            tz = ZoneInfo(str(cfg.get("timezone", "UTC")))
        except Exception:  # noqa: BLE001
            tz = timezone.utc
        dt = datetime.fromtimestamp(now, tz)
        minutes_now = dt.hour * 60 + dt.minute
        for window in windows:
            days = window.get("days")
            if days is not None and dt.weekday() not in list(days):
                continue
            start = _hhmm(window.get("start", "00:00"))
            end = _hhmm(window.get("end", "23:59"))
            if start <= end:
                if start <= minutes_now <= end:
                    return True
            else:  # window wraps past midnight
                if minutes_now >= start or minutes_now <= end:
                    return True
        return False

    # =================================================================
    # filters
    # =================================================================
    def _trend(self, asset: str, now: float) -> str:
        cfg = self.config.filter_cfg("trend")
        series = self.series.get(asset)
        if series is None:
            return "unknown"
        timeframe = str(cfg.get("timeframe", "1h")).lower()
        bucket = {"1h": 3600, "4h": 14400, "15m": 900, "5m": 300}.get(timeframe, 3600)
        bars = series.bars(bucket, count=400, now=now)
        return trend_from_bars(
            bars,
            int(cfg.get("fast_ema", 12)),
            int(cfg.get("slow_ema", 26)),
            float(cfg.get("flat_band_pct", 0.02)),
        )

    def _correlation(self, asset: str, now: float) -> Tuple[Optional[float], Optional[float]]:
        """(correlation with the other metal, other metal's move in %)"""
        cfg = self.config.filter_cfg("correlation")
        lookback = float(cfg.get("lookback_minutes", 15))
        others = [name for name in self.assets if name != asset]
        for other in others:
            a = self.series.get(asset)
            b = self.series.get(other)
            if a is None or b is None:
                continue
            corr = correlation(a, b, int(lookback), now)
            move = b.pct_change(lookback * 60, now)
            if corr is not None:
                return corr, move
        return None, None

    def _dxy_direction(self) -> str:
        provider = self.macro.get("dxy")
        return getattr(provider, "direction", "unknown") if provider else "unknown"

    def _news_block(self, now: float) -> Tuple[Optional[str], bool]:
        """
        Add-on 1: economic calendar.

        Returns ``(reason, suppress)``:

        * reason   - human readable description of the upcoming event, or
                     None when no relevant event is near.
        * suppress - True when alerts must not be sent at all ("pause" mode).
                     In "flag" mode the reason is only attached to the alert.
        """
        cfg = self.config.get("news_calendar", {}) or {}
        if not cfg.get("enabled"):
            return None, False
        calendar = self.macro.get("calendar")
        if calendar is None:
            return None, False
        events = calendar.active_events(now)
        if not events:
            return None, False
        titles = ", ".join(e.title for e in events[:3])
        reason = f"high-impact USD event nearby: {titles}"
        suppress = str(cfg.get("mode", "pause")).lower() == "pause"
        return reason, suppress

    def _comex_ok(self, asset: str) -> Tuple[bool, Optional[float]]:
        """
        Add-on 2: COMEX futures cross-check.

        Returns (agrees, move_pct).  When the add-on is off, everything agrees.
        """
        cfg = self.config.get("comex", {}) or {}
        if not cfg.get("enabled"):
            return True, None
        provider = self.macro.get("comex")
        if provider is None:
            return True, None
        move = (getattr(provider, "moves", {}) or {}).get(asset)
        if move is None:
            return True, None  # no data -> do not block the signal
        if not cfg.get("require_agreement", False):
            return True, move
        return abs(move) >= float(cfg.get("min_move_pct", 0.05)), move

    # =================================================================
    # the per-window alert cap
    # =================================================================
    def _window_seconds(self) -> float:
        """Length of the alert window in seconds (900 = one 15-minute contract)."""
        risk = self.config.get("risk", {}) or {}
        return float(risk.get("alert_window_s", 900) or 900)

    def _window_cap(self) -> int:
        """Max alerts per window; 0 = unlimited."""
        risk = self.config.get("risk", {}) or {}
        return int(risk.get("max_alerts_per_window", 0) or 0)

    def _window_bucket(self, now: float) -> int:
        """
        The window a timestamp belongs to.

        The buckets are aligned to the epoch, so they start at :00, :15,
        :30 and :45 - the same quarters the Kalshi 15-minute contracts
        use.
        """
        return int(now // self._window_seconds())

    def _window_count(self, now: float) -> int:
        return self._window_alerts.get(self._window_bucket(now), 0)

    def _window_ok(self, now: float) -> bool:
        """Is there room for one more alert in this window?"""
        cap = self._window_cap()
        if cap <= 0:
            return True
        return self._window_count(now) < cap

    def _count_window_alert(self, now: float) -> None:
        bucket = self._window_bucket(now)
        self._window_alerts[bucket] = self._window_alerts.get(bucket, 0) + 1

    def _seed_window_counter(self) -> None:
        """
        Fill the counter of the current window from the journal.

        The counter only lives in memory, so a restart would otherwise
        hand out a fresh allowance in the middle of a busy window.  The
        journal holds every alert that was fired, so the rows of the
        current window are counted once at startup.

        Note that this is per machine: the Windows bot and the mac13 bot
        keep their own journals and their own counters, so together they
        may still produce up to twice the configured number of alerts.
        """
        if self.logbook is None or self._window_cap() <= 0:
            return
        now = self.clock()
        window_s = self._window_seconds()
        start = self._window_bucket(now) * window_s
        try:
            count = self.logbook.count_since(start)
        except Exception:  # noqa: BLE001 - a broken journal must not stop the bot
            log.warning("could not seed the window alert counter", exc_info=True)
            return
        # The rows of the previous run were archived when this process
        # started, so they are not in the journal any more - but they are
        # alerts of this window and must keep counting.
        count += self._archived_alerts_since(start)
        if count:
            self._window_alerts[self._window_bucket(now)] = count
            log.info("window alert counter seeded from the journal: %d alert(s) so far", count)

    def _archived_alerts_since(self, ts: float) -> int:
        """How many of the archived rows of the last run are at or after ``ts``."""
        count = 0
        for row in self._archived_rows:
            alert_ts = _alert_ts_of(row)
            if alert_ts is not None and alert_ts >= ts:
                count += 1
        return count

    def _seed_risk_state(self) -> None:
        """
        Seed the risk state from the journal.

        The realized P/L of the day has to survive a restart: a daily loss
        limit that can be reset by restarting the bot is not a limit.  The
        same is true for the alerts of the day and for the positions that are
        still open - they are all read back from the journal, so the book is
        the same after a restart as it was before it.

        The rows of the run that was archived at startup are not in the
        journal any more, so they are seeded from the archive instead: their
        P/L and their alert count belong to the day they were fired on.  They
        do not open a position - the archive took them away from the bot, so
        the bot will never settle them.
        """
        if self._archived_rows:
            self._risk.seed_from_rows(self._archived_rows, include_open_positions=False)
        if self.logbook is None:
            return
        try:
            from .report import read_rows

            rows = read_rows(self.logbook.path)
        except Exception:  # noqa: BLE001 - a broken journal must not stop the bot
            log.warning("could not seed the risk state", exc_info=True)
            return
        if not rows:
            return
        self._risk.seed_from_rows(rows)

    # =================================================================
    # the exchange rules of a 15-minute contract (P2-1)
    # =================================================================
    def _settlement_cfg(self) -> Dict[str, Any]:
        return self.config.get("settlement", {}) or {}

    def _min_minutes_left(self) -> float:
        """
        How close to the close a new entry may still be advised.

        Kalshi stops accepting orders at the close and rejects an order
        that is placed in the last minutes before it (MARKET_INACTIVE), so
        an entry in the last minute or two of a window is asymmetric: the
        fill risk and the settlement risk do not match.  0 = no guard.
        """
        return float(self._settlement_cfg().get("min_minutes_left", 0) or 0)

    def _close_guard_reason(self, minutes_left: Optional[float]) -> Optional[str]:
        """Why this contract must not produce a new alert right now."""
        return close_guard_reason(minutes_left, self._min_minutes_left())

    def _use_official_result(self) -> bool:
        """
        Book the official Kalshi settlement of a contract instead of the
        bot's own reading of the price at the close.

        Off by default: the outcome of a live alert is booked from the price
        the bot read itself, and the official result is a sidecar
        (see README "The settlement basis").  Switching it on makes the
        journal wait for Kalshi to finalize the market (a few seconds after
        the close) and book *its* verdict - the same basis the exchange
        uses.
        """
        return bool(self._settlement_cfg().get("use_official_result", False))

    def _official_grace_s(self) -> float:
        """
        How long the bot waits for Kalshi to finalize a closed contract.

        ``0`` is a real value: it means "do not wait", so the alert is
        settled from the bot's own price at once.
        """
        value = self._settlement_cfg().get("official_grace_s", 120)
        if value is None:
            return 120.0
        try:
            return float(value)
        except (TypeError, ValueError):
            return 120.0

    async def _official_source_note(self, asset: str) -> str:
        """
        What the official reference source says about this asset.

        The reading is a *measurement*, never a decision: it does not
        change the outcome, it is written into the notes of the journal
        row so that Kalshi's own settlement and the official source can be
        compared afterwards (P0-2).

        Without the client, or with the client switched off, this is ""
        and no request is made.
        """
        client = self.official
        if client is None or not getattr(client, "enabled", False):
            return ""
        try:
            reading = await client.reading_for(asset)
        except Exception as exc:  # noqa: BLE001 - a reading must never kill the loop
            log.warning("could not read the official reference of %s: %s", asset, exc)
            return ""
        if reading is None:
            return ""
        try:
            return reading.note_text()
        except Exception as exc:  # noqa: BLE001
            log.warning("could not format the official reference of %s: %s", asset, exc)
            return ""

    def _check_window_alignment(self) -> None:
        """
        The per-window alert quota must line up with the contract window.

        The buckets are aligned to the epoch, so they only start at :00,
        :15, :30 and :45 - the quarters of the Kalshi 15-minute contracts -
        while the window is 900 s long.
        """
        problem = window_problem(self._window_seconds())
        if problem:
            log.warning(
                "the alert window does not match the Kalshi contract window: %s",
                problem,
            )

    # =================================================================
    # the per-contract guards (one setup per contract, exposure cap)
    # =================================================================
    def _one_setup_per_contract(self) -> bool:
        """
        May only one setup hold an open alert on a contract?

        Off by default.  The recorded journal showed two setups stacking on
        the same contract - including a pair that advised the opposite sides
        of the same contract minutes apart.  When the guard is on, the first
        setup that fires keeps the contract and the others are told why.
        """
        risk = self.config.get("risk", {}) or {}
        return bool(risk.get("one_setup_per_contract", False))

    def _max_open_exposure_cents(self) -> int:
        """
        Max open exposure per asset, in cents (0 = no cap).

        The exposure is the sum of the entry prices of the alerts of that
        asset that are still open - i.e. what it would cost to open all of
        them at once.  The first alert of an asset always goes through: the
        cap limits the *additional* ones, so a single position can never be
        blocked by its own size.
        """
        risk = self.config.get("risk", {}) or {}
        return int(risk.get("max_open_exposure_cents", 0) or 0)

    @staticmethod
    def _still_open(alert: ActiveAlert) -> bool:
        """
        Is this alert still an open position?

        An alert that hit its take profit is closed: the journal books it as
        ``tp`` right away and a restart does not adopt it again.  It
        therefore does not count towards the open exposure and it does not
        hold the contract for the other setups.
        """
        return not alert.tp_hit and not alert.settled

    def _open_alerts_for_ticker(self, ticker: str) -> List[ActiveAlert]:
        """The alerts that are still open on this contract."""
        return [
            a for a in self._active.values()
            if a.ticker == ticker and self._still_open(a)
        ]

    def _open_exposure_cents(self, asset: str) -> int:
        """The open exposure of one asset, in cents."""
        return sum(
            a.entry_ask for a in self._active.values()
            if a.asset == asset and self._still_open(a)
        )

    def _total_open_exposure_cents(self) -> int:
        """The open exposure over all assets, in cents."""
        return sum(
            a.entry_ask for a in self._active.values()
            if self._still_open(a)
        )

    # =================================================================
    # the advisory exit (stop) level
    # =================================================================
    def _stop_threshold(self, alert: ActiveAlert) -> Optional[int]:
        """
        The price the traded side has to reach for the exit advice.

        Two ways to say it, both per setup and both off by default:
        ``stop_loss_cents`` (an absolute distance from the entry price) and
        ``stop_loss_pct`` (a share of the entry price).  The absolute value
        wins when both are set.

        The level is read from the configuration every time, so a restart or
        a runtime ``/set`` is picked up - it is never a memory of the moment
        the alert fired.
        """
        settings = self.effective_settings(alert.asset, alert.setup)
        cents = int(settings.get("stop_loss_cents", 0) or 0)
        if cents > 0:
            return alert.entry_ask - cents
        pct = float(settings.get("stop_loss_pct", 0) or 0)
        if pct > 0:
            return alert.entry_ask - int(round(alert.entry_ask * pct / 100.0))
        return None

    def _exit_bid(self, contract: Contract, direction: str) -> Optional[int]:
        """
        The bid of the traded side - the price an exit would really get.

        The mid price is not used on purpose: the mid falls back to the last
        traded price, which is not an exit quote at all.
        """
        if direction.upper() == "YES":
            return contract.yes_bid
        return contract.no_bid

    # =============================================================
    # the depth of the book (P0-1)
    # =============================================================

    def _depth_enabled(self) -> bool:
        """Is the depth capture switched on?"""
        return self._depth is not None and bool(getattr(self._depth, "enabled", True))

    async def _capture_depth(
        self,
        ticker: str,
        asset: str,
        event: str,
        direction: str,
        now: float,
    ) -> Optional[Any]:
        """
        Read the depth of the book of one market and write it to the sidecar.

        Best effort, never fatal: a 429, a timeout or a body that is not a
        book means "no measurement", not a problem.  Nothing here can change
        an alert.
        """
        if not self._depth_enabled() or self.kalshi_client is None:
            return None
        try:
            payload = await self.kalshi_client.get_orderbook(ticker, timeout=DEPTH_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a lookup must never kill the loop
            log.debug("depth lookup for %s failed: %s", ticker, exc)
            return None
        try:
            # The event time is ``now`` (the alert), the sampling time is the
            # moment the answer came back: the two are a HTTP round trip
            # apart and the prices belong to the second one.
            snapshot = parse_orderbook(
                payload, ticker=ticker, ts=now, sampled_ts=time.time()
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("could not read the depth of %s: %s", ticker, exc)
            return None
        if snapshot is None:
            return None
        try:
            self._depth.record(snapshot, event=event, asset=asset, direction=direction)
        except Exception as exc:  # noqa: BLE001 - the recorder never raises, but just in case
            log.warning("could not record the depth of %s: %s", ticker, exc)
        return snapshot

    def _schedule_depth(
        self,
        ticker: str,
        asset: str,
        event: str,
        direction: str,
        now: float,
    ) -> None:
        """
        Capture the depth in the background.

        The alert is sent and journalled *before* this is called, and the
        capture runs in its own task: a slow or a dead order book must never
        hold up an alert.
        """
        if not self._depth_enabled():
            return
        try:
            task = asyncio.ensure_future(
                self._capture_depth(ticker, asset, event, direction, now)
            )
        except RuntimeError:  # pragma: no cover - no running loop
            return
        self._depth_tasks.add(task)
        task.add_done_callback(self._depth_done)

    def _depth_done(self, task: Any) -> None:
        self._depth_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.warning("the depth capture failed: %s", exc)

    async def drain_depth_tasks(self) -> None:
        """Wait for the depth captures that are still running (used by tests)."""
        while self._depth_tasks:
            await asyncio.gather(*list(self._depth_tasks), return_exceptions=True)

    async def _check_stop_advisory(
        self,
        alert: ActiveAlert,
        contract: Contract,
        now: Optional[float] = None,
    ) -> None:
        """
        Send the exit advice when the position lost too much.

        The bot never trades: this is a reminder, nothing else.  It is sent
        once per alert and it is not written to the journal - the journal
        format stays what it is.

        An expired contract is left alone: Kalshi settles it on its own,
        so there is nothing left to close and the advice would be late.
        """
        if alert.stop_warned or alert.tp_hit or alert.settled:
            return
        if now is not None and alert.close_time and now >= alert.close_time:
            return
        threshold = self._stop_threshold(alert)
        if threshold is None:
            return
        bid = self._exit_bid(contract, alert.direction)
        if bid is None or bid > threshold:
            return
        alert.stop_warned = True
        await self._send(self.format_stop_advisory(alert, bid, threshold, now))

    def format_stop_advisory(
        self,
        alert: ActiveAlert,
        bid: int,
        threshold: int,
        now: Optional[float] = None,
    ) -> str:
        label = self.asset_label(alert.asset)
        setup_label = SETUP_LABELS.get(alert.setup, alert.setup)
        loss = alert.entry_ask - bid
        body = (
            f"<b>[{label}]</b> ⚠️ EXIT ADVISORY - {setup_label}\n"
            f"Ticker: <code>{alert.ticker}</code>\n"
            f"Buy {alert.direction} at {alert.entry_ask}¢ is worth {bid}¢ now "
            f"(-{loss}¢, stop level {threshold}¢)\n"
            f"Consider closing the position - the bot does not trade."
        )
        # Close to the expiry an exit order can be rejected (P2-1): the
        # book closes at the close, so the advice would be a promise the
        # exchange cannot keep.
        minutes_left = None
        if now is not None and alert.close_time:
            minutes_left = max(0.0, (alert.close_time - now) / 60.0)
        warning = exit_rejection_warning(minutes_left, self._min_minutes_left())
        if warning:
            body += f"\n⚠️ {html.escape(warning)}"
        return body

    # =================================================================
    # cooldown
    # =================================================================
    def _cooldown_ok(self, asset: str, setup: str, ticker: str, now: float) -> bool:
        """One alert per setup per contract window, plus risk limits."""
        key = f"{asset}|{setup}|{ticker}"
        if key in self._fired_at:
            return False  # already alerted on this contract

        risk = self.config.get("risk", {}) or {}
        cooldown = float(risk.get("per_asset_cooldown_s", 0) or 0)
        last = self._asset_last_alert.get(asset)
        if cooldown and last is not None and (now - last) < cooldown:
            return False

        max_per_hour = int(risk.get("max_alerts_per_hour", 0) or 0)
        if max_per_hour:
            recent = [t for t in self._asset_alert_times.get(asset, []) if (now - t) <= 3600]
            if len(recent) >= max_per_hour:
                return False
        return True

    # =================================================================
    # alert sending
    # =================================================================
    def format_alert(self, asset: str, candidate: Candidate, contract: Contract) -> str:
        """The Telegram alert body (HTML parse mode)."""
        label = self.asset_label(asset)
        setup_label = SETUP_LABELS.get(candidate.setup, candidate.setup)
        tp = candidate.tp_target
        tp_text = f"Take profit: {tp}¢ (entry {candidate.entry_ask}¢)" if tp else "Take profit: hold to expiry"
        reasons = "\n".join(f"• {html.escape(r)}" for r in candidate.reasons)
        target = f"{contract.target_price:.4f}" if contract.target_price is not None else "n/a"
        price = f"{candidate.price_at_alert:.4f}" if candidate.price_at_alert is not None else "n/a"
        minutes = f"{candidate.minutes_left:.1f}" if candidate.minutes_left is not None else "n/a"
        max_entry = candidate.max_entry
        body = (
            f"<b>[{label}]</b> {setup_label}\n"
            f"Ticker: <code>{contract.ticker}</code>\n"
            f"Target price: {target}\n"
            f"Direction: <b>Buy {candidate.direction}</b>\n"
            f"Current ask: {candidate.entry_ask}¢ (max entry {max_entry}¢)\n"
            f"{tp_text}\n"
            f"Time left: {minutes} min\n"
            f"Underlying: {price}\n"
            f"{reasons}"
        )
        if self.node_id:
            # Which box fired this (P1-6) - two boxes run the same rules.
            body += f"\nNode: {html.escape(self.node_id)}"
        return body

    def format_tp_hit(self, alert: ActiveAlert, hit_ask: int) -> str:
        label = self.asset_label(alert.asset)
        setup_label = SETUP_LABELS.get(alert.setup, alert.setup)
        return (
            f"<b>[{label}]</b> ✅ TAKE PROFIT HIT - {setup_label}\n"
            f"Ticker: <code>{alert.ticker}</code>\n"
            f"Buy {alert.direction} at {alert.entry_ask}¢ took profit at {hit_ask}¢ "
            f"(target {alert.tp_target}¢)\n"
            f"Consider closing the position."
        )

    async def _send(self, text: str) -> None:
        if self.dry_run:
            log.info("[dry-run] %s", text)
            return
        if not self.alert_enabled:
            # This box is muted (P1-6): it records and measures, but the
            # other box already sends the same signal.
            log.info("[node %s muted] %s", self.node_id or "?", text.replace("\n", " "))
            return
        if self.telegram is None:
            log.info("[no-telegram] %s", text)
            return
        await self.telegram.send(text)

    # =================================================================
    # health
    # =================================================================
    async def check_health(self, now: float) -> None:
        """
        Send a Telegram message when a feed disconnects or goes stale.

        One message per state change (plus a re-notification after
        ``health.re_notify_s`` seconds), so a long outage does not flood
        the chat.

        Both sides are watched, because both can stop every alert: the price
        feed (Pyth) and the market feed (Kalshi).  The message always names
        the cause - "no price data" without saying *why* is useless at 3am.
        """
        stale_after = float(self.config.get("pyth.stale_after_s", 90) or 90)
        startup_grace = float(self.config.get("pyth.startup_grace_s", 60) or 60)
        for asset in self.assets:
            # ---- the price feed -------------------------------------
            feed = self.feeds.get(asset)
            problem: Optional[str] = None
            kind: Optional[str] = None
            if feed is not None:
                age = feed.stale_seconds(now)
                reason = getattr(feed, "last_error", None)
                uptime = float(getattr(feed, "uptime_seconds", lambda _n=None: 0.0)(now))
                if age is None:
                    # No live tick yet.  Right after a restart the websocket
                    # still has to connect, so stay quiet for a moment -
                    # unless there is a hard error (missing key, denied
                    # entitlement) that will not fix itself.  A transient
                    # error (rate limited websocket, timeout) keeps the
                    # grace period: it is usually over before it expires.
                    if uptime < startup_grace and not is_permanent_feed_error(reason):
                        problem = None
                    elif uptime >= startup_grace:
                        problem = f"no price data received yet (started {int(uptime)}s ago)"
                        kind = "no-data"
                    else:
                        problem = "no price data received yet"
                        kind = "no-data"
                elif age > stale_after:
                    problem = f"no price update for {int(age)}s"
                    kind = "stale"
                elif not getattr(feed, "connected", True) and reason:
                    problem = f"feed disconnected: {reason}"
                    kind = "disconnected"
                if problem and reason and "disconnected" not in problem:
                    problem = f"{problem} ({reason})"
            await self._health_send(f"pyth:{asset}", asset, problem, now, kind)

            # ---- the market feed ------------------------------------
            if not self.kalshi_attached:
                continue
            if self.contracts.get(asset) is None:
                since = self._contract_missing_since.setdefault(asset, now)
                if (now - since) >= 60:
                    reason = (
                        self.kalshi_status.get(asset)
                        or self.kalshi_error
                        or "no market data returned"
                    )
                    await self._health_send(
                        f"kalshi:{asset}", asset, f"no contract data from Kalshi ({reason})", now,
                        kind="no-contract",
                    )
                else:
                    self._health_state.pop(f"kalshi:{asset}", None)
            else:
                self._contract_missing_since.pop(asset, None)
                self._health_state.pop(f"kalshi:{asset}", None)

    def _health_re_notify_s(self) -> float:
        """
        How often an unchanged health problem is repeated (0 = only once).

        The first message of an outage always goes out immediately.  After
        that the same problem is repeated with this interval, so a feed
        that is dead for days does not turn into a message every ten
        minutes.  ``0`` means "once per outage": the next message only
        comes when the problem changes or when it goes away.
        """
        raw = self.config.get("health.re_notify_s", 600)
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            return 600.0

    async def _health_send(
        self,
        key: str,
        asset: str,
        problem: Optional[str],
        now: float,
        kind: Optional[str] = None,
    ) -> None:
        """
        Send (and rate limit) one health message for a feed.

        ``kind`` is the stable identity of the problem ("stale", "no-data",
        "disconnected", ...).  The message text itself may contain a number
        that changes every second ("no price update for 13465s"), so the
        de-duplication must NOT compare the text - otherwise the bot would
        send the same health alert on every single tick.
        """
        if problem is None:
            self._health_state.pop(key, None)
            return
        problem_kind = kind or problem
        previous = self._health_state.get(key)
        last_sent = self._health_last.get(key, 0.0)
        repeat = previous == problem_kind
        if repeat:
            interval = self._health_re_notify_s()
            if interval <= 0 or (now - last_sent) < interval:
                return
        self._health_state[key] = problem_kind
        self._health_last[key] = now
        again = " (still down)" if repeat else ""
        await self._send(
            f"⚠️ <b>Health alert</b> - {self.asset_label(asset)} feed problem: {problem}. "
            f"Alerts for this asset are paused until data resumes.{again}"
        )

    # =================================================================
    # the prices a pass decides on
    def decision_windows(self) -> List[float]:
        """
        The look-back windows the setups read on every pass.

        The dip setup measures the net move over ``bounce_window_s``, the
        momentum setup over ``window_s``.  The recorder has to write the
        price at the start of every one of these windows, so a replay can
        measure exactly the move the live run measured.
        """
        out: set = set()
        for asset in self.assets:
            for setup in ("dip", "momentum"):
                if not self.config.setup_enabled(asset, setup):
                    continue
                s = self.effective_settings(asset, setup)
                if setup == "dip":
                    out.add(round(float(s.get("bounce_window_s", 60)), 6))
                else:
                    out.add(round(float(s.get("window_s", 45)), 6))
        return sorted(out)

    def _needs_window_lows(self) -> bool:
        """True when a setup measures its bounce off the low of a window."""
        for asset in self.assets:
            if not self.config.setup_enabled(asset, "dip"):
                continue
            if bool(self.effective_settings(asset, "dip").get("min_bounce_from_low", True)):
                return True
        return False

    # -----------------------------------------------------------------
    # How fresh the prices are
    # -----------------------------------------------------------------
    def _feed_age(self, asset: str, series: PriceSeries, now: float) -> Optional[float]:
        """
        How long the price feed of this asset has been silent.

        The feed knows when it was last alive.  The alternative sources push
        a heartbeat about once a second, so a quiet market does not look
        like a dead feed any more.  Without a feed (a replay) the age of
        the last price is used - which is what the engine always used.
        """
        feed = (self.feeds or {}).get(asset)
        if feed is not None:
            age = feed.stale_seconds(now)
            if age is not None:
                return age
        return series.stale_seconds(now)

    def _setup_window(self, settings: Dict[str, Any], setup: str) -> float:
        """
        The look-back window of a setup (0 when the setup has none).

        The dip setup measures its bounce over "bounce_window_s", the
        momentum setup its move over "window_s".
        """
        if setup == "dip":
            return float(settings.get("bounce_window_s", 60) or 0)
        if setup == "momentum":
            return float(settings.get("window_s", 45) or 0)
        return 0.0

    def _tick_in_window(self, asset: str, now: float, window_s: float) -> bool:
        """
        Did this asset trade inside the window?

        Only the alternative sources can be quiet: they keep the socket
        alive while the market does not trade, and a window measured
        between two old ticks is a move that ended long before the window
        did.  Every other path (the Pyth feed, a replay) keeps the old
        behaviour.
        """
        feed = (self.feeds or {}).get(asset)
        if feed is None or not hasattr(feed, "price_age_seconds"):
            return True
        age = feed.price_age_seconds(now)
        if age is None:
            return False
        return age <= float(window_s)

    def capture_prices(
        self,
        asset: str,
        series: PriceSeries,
        now: float,
        windows: List[float],
        lows_needed: bool = False,
    ) -> None:
        """
        Freeze the prices this pass decides on, and write them down.

        The values are pinned into the series, so the setups read exactly
        what ends up in the recording: a price tick that arrives in the
        middle of the evaluation can no longer change the decision half
        way through.  The recording keeps

            [price, price_ts, current, past_of_window_0, ...]

        per asset - the price the setup saw, the time of that price, the
        price the move is measured from and the price at the start of
        every look-back window.
        """
        newest = series.last()
        if newest is None:
            return
        current, _ = series.pct_change_inputs(windows[0], now) if windows else (
            series.price_at_or_before(now),
            None,
        )
        if current is None:
            current = newest.price
        pasts = [series.price_at_or_before(now - w) for w in windows]
        series.set_override(newest.ts, newest.price)
        for window, past in zip(windows, pasts):
            series.set_window_inputs(window, current, past)
        row: List[Any] = [newest.price, newest.ts, current]
        row.extend(pasts)
        self._snapshot.setdefault("px", {})[asset] = row
        if lows_needed:
            lows: Dict[str, List[float]] = {}
            for window in windows:
                point = series.min_point_since(now - window, now)
                if point is not None:
                    lows[str(window)] = [point.price, point.ts]
            if lows:
                self._snapshot.setdefault("lo", {})[asset] = lows

    def price_snapshot(self) -> Dict[str, Any]:
        """The prices of the last pass - the payload of a tick marker."""
        return self._snapshot

    def enabled_filters(self) -> List[str]:
        """The filters that are switched on (they are not part of a replay)."""
        return [name for name in ("trend", "correlation", "dxy") if self.config.filter_enabled(name)]

    # =================================================================
    # main evaluation
    # =================================================================
    async def tick(self, now: Optional[float] = None) -> List[Candidate]:
        """
        One evaluation pass.  Returns the list of candidates that fired.

        Called once per second by the live loop and once per tick marker
        by the replay driver.
        """
        now = now if now is not None else self.clock()
        fired: List[Candidate] = []
        paused = self.paused()
        news_reason, news_suppress = self._news_block(now)
        stale_after = float(self.config.get("pyth.stale_after_s", 90) or 90)
        risk = self.config.get("risk", {}) or {}
        min_volume = int(risk.get("min_contract_volume", 0) or 0)

        # The prices of this pass.  They are frozen before the setups
        # read them, so the recording holds exactly the numbers the
        # decision was made on.
        windows = self.decision_windows()
        lows_needed = self._needs_window_lows()
        self._snapshot = {"w": windows, "px": {}}
        if self.freeze_prices:
            for series in self.series.values():
                series.clear_pins()

        for asset in self.assets:
            contract = self.contracts.get(asset)
            series = self.series.get(asset)
            # Fresh reason map for this tick - it is replaced, not merged, so
            # a stale reason from a previous window never shows up.
            reasons: Dict[str, str] = {}
            self._watch_reasons[asset] = reasons
            self._watch_notes.pop(asset, None)
            # Freeze the prices of this asset - even when it is not
            # evaluated below, so a replay sees the same feed age.
            if series is not None and self.freeze_prices:
                self.capture_prices(asset, series, now, windows, lows_needed)
            if contract is None or series is None:
                self._watch_notes[asset] = (
                    (self.kalshi_status.get(asset) or "no contract discovered yet")
                    if contract is None
                    else "no price feed yet"
                )
                continue

            # ---- never evaluate on a stale feed -----------------------
            # The health message promises that alerts are paused while the
            # feed is dead, so the decision logic has to honour that too.
            # The age of the feed is the age of its last sign of life: the
            # alternative sources push a heartbeat about once a second, so
            # a quiet market is not a dead feed any more.  Without a feed
            # (a replay) the age of the last price is used.
            age = self._feed_age(asset, series, now)
            if age is None or age > stale_after:
                self._watch_notes[asset] = (
                    "no price yet" if age is None else f"price feed stale ({age:.0f}s old)"
                )
                continue

            price = series.last_price()
            # Keep the odds history fresh for the momentum setup.
            self.odds.setdefault(asset, OddsHistory(window_s=600.0))
            self.odds[asset].add(now, contract.yes_ask)

            if not self.in_trading_hours(asset, now):
                self._watch_notes[asset] = "outside trading hours"
                continue

            # ---- exchange guard: no new entry close to the close ------
            # Kalshi stops accepting orders at the close and rejects an
            # order that is placed in the last minutes before it
            # (MARKET_INACTIVE).  An entry that close to the expiry is
            # asymmetric, so the bot does not advise one (P2-1).
            guard = self._close_guard_reason(contract.minutes_left(now))
            if guard:
                self._watch_notes[asset] = guard
                continue

            # ---- liquidity gate --------------------------------------
            if min_volume and (contract.volume or 0) < min_volume:
                self._watch_notes[asset] = (
                    f"volume {int(contract.volume or 0)} below the minimum {min_volume}"
                )
                continue

            for setup in ("dip", "momentum", "fade"):
                if not self.config.setup_enabled(asset, setup):
                    continue
                evaluator = EVALUATORS.get(setup)
                if evaluator is None:
                    continue

                settings = self.effective_settings(asset, setup)
                # A setup measures a move over a window.  When the market is
                # quiet the feed stays alive (the heartbeat keeps coming) but
                # no new trade arrives, and the window would be measured
                # between two old ticks - a move that ended long before the
                # window did.  Such a setup waits for a real tick.
                window = self._setup_window(settings, setup)
                if window and not self._tick_in_window(asset, now, window):
                    reasons[setup] = (
                        f"no price update in the last {window:.0f}s (the market is quiet)"
                    )
                    continue

                ctx = SetupContext(
                    asset=asset,
                    now=now,
                    contract=contract,
                    price=price,
                    series=series,
                    ask_yes=contract.yes_ask,
                    ask_no=contract.ask_for("NO"),
                    minutes_left=contract.minutes_left(now),
                    odds=self.odds[asset],
                    settings=settings,
                    setup=setup,
                )
                candidate = evaluator(ctx)
                if candidate is None:
                    # The evaluator wrote the reason it did not fire.
                    reasons[setup] = ctx.last_reason or "conditions not met"
                    continue

                # ---- filters: all enabled filters must agree -------------
                corr, other_move = self._correlation(asset, now)
                inputs = FilterInputs(
                    asset=asset,
                    now=now,
                    setup=setup,
                    direction=candidate.direction,
                    trend=self._trend(asset, now),
                    correlation=corr,
                    dxy_direction=self._dxy_direction(),
                    other_return_pct=other_move,
                )
                results = evaluate_all(self.config, inputs, self.series, [a for a in self.assets if a != asset])
                blocked = [r.name for r in results if not r.passed]
                if blocked:
                    reasons[setup] = f"blocked by filter: {', '.join(blocked)}"
                    continue

                # ---- add-on 2: COMEX agreement ---------------------------
                comex_ok, _move = self._comex_ok(asset)
                if not comex_ok:
                    reasons[setup] = "COMEX futures disagree"
                    continue

                # ---- cap: at most N alerts per window -------------------
                if not self._window_ok(now):
                    reasons[setup] = (
                        f"window cap reached ({self._window_cap()} alerts per "
                        f"{int(self._window_seconds() // 60)} min)"
                    )
                    continue

                # ---- cooldown --------------------------------------------
                if not self._cooldown_ok(asset, setup, contract.ticker, now):
                    reasons[setup] = "cooldown (already alerted on this contract)"
                    continue

                # ---- one setup per contract -----------------------------
                if self._one_setup_per_contract() and self._open_alerts_for_ticker(contract.ticker):
                    reasons[setup] = "another setup already alerted on this contract"
                    continue

                # ---- open exposure cap -----------------------------------
                exposure_cap = self._max_open_exposure_cents()
                if exposure_cap > 0:
                    open_exposure = self._open_exposure_cents(asset)
                    if open_exposure > 0 and open_exposure + int(candidate.entry_ask) > exposure_cap:
                        reasons[setup] = (
                            f"open exposure {open_exposure}c + {candidate.entry_ask}c "
                            f"> cap {exposure_cap}c"
                        )
                        continue

                if paused:
                    reasons[setup] = "alerts are paused"
                    continue
                if news_suppress:
                    reasons[setup] = f"news pause: {news_reason or 'high-impact event nearby'}"
                    continue

                blocked_reason = await self._fire(
                    asset, setup, candidate, contract, now, results, news_reason)
                if blocked_reason:
                    reasons[setup] = f"blocked by risk limit: {blocked_reason}"
                    continue
                reasons[setup] = "FIRED"
                fired.append(candidate)

        self._log_watch_summary(now)
        return fired

    # =================================================================
    # "why is it quiet?" reporting
    # =================================================================
    def _log_watch_summary(self, now: float) -> None:
        """
        Log one line per asset with what the bot watches and why it did not
        alert.

        Without Telegram this log is the only output, so it has to explain
        the silence: which contract, which prices, and what each setup is
        waiting for.  The interval comes from ``logging.watch_summary_s``
        (0 disables it).
        """
        interval = float(self.config.get("logging.watch_summary_s", 60) or 0)
        if interval <= 0:
            return
        if now - self._watch_logged_at < interval:
            return
        self._watch_logged_at = now
        for asset in self.assets:
            line = self._watch_line(asset, now)
            if line:
                log.info(line)

    def _watch_line(self, asset: str, now: float) -> str:
        """One human readable line: what we watch and why nothing fired."""
        contract = self.contracts.get(asset)
        note = self._watch_notes.get(asset)
        reasons = self._watch_reasons.get(asset) or {}
        if contract is None:
            return f"[{asset}] {note or 'no contract discovered yet'}"

        series = self.series.get(asset)
        price = series.last_price() if series is not None else None
        target = contract.target_price

        parts = [f"[{asset}] watching {contract.ticker}"]
        if price is not None:
            price_text = f"price {price:.3f}"
            if target is not None:
                price_text += f" (target {target:.3f})"
            parts.append(price_text)
        parts.append(f"YES {_cents(contract.yes_ask)} / NO {_cents(contract.ask_for('NO'))}")
        minutes = contract.minutes_left(now)
        if minutes is not None:
            parts.append(f"{minutes:.1f} min left")
        if note:
            parts.append(note)

        if reasons:
            body = " | ".join(f"{setup}: {reason}" for setup, reason in reasons.items())
            if any(reason == "FIRED" for reason in reasons.values()):
                parts.append(body)
            else:
                parts.append(f"no alert: {body}")
        return " | ".join(parts)

    async def _fire(
        self,
        asset: str,
        setup: str,
        candidate: Candidate,
        contract: Contract,
        now: float,
        filter_results,
        news_reason: Optional[str],
    ) -> Optional[str]:
        """
        Send the alert, journal it, and start watching it for TP/settlement.

        Returns ``None`` when the alert was advised and the reason why it was
        not when a risk limit said no.  The limit is asked *before* the alert
        is sent and before anything is written to the journal: an alert that
        a live account would not be allowed to take must not reach the
        trader either.
        """
        # ---- the risk layer (P0-4) ------------------------------------
        # The stake of the alert: the entry price of the contracts it would
        # open.  One contract per alert is the paper model of the bot.
        stake = int(candidate.entry_ask) * max(1, self._risk.limits.contracts_per_alert)
        decision = self._risk.decide(
            asset,
            stake,
            now,
            open_exposure=self._open_exposure_cents(asset),
            total_exposure=self._total_open_exposure_cents(),
        )
        if not decision.allowed:
            log.warning(
                "[%s] %s: not advised - %s",
                asset,
                setup,
                decision.reason,
            )
            return decision.reason

        # ---- the other machine (P1-6) ---------------------------------
        # The claim is taken *after* the risk layer said yes and *before*
        # the alert is sent: a signal that the risk layer blocks must not
        # silence the other box, and a signal that is a duplicate must not
        # be sent twice.  The claim fails open - when the shared place
        # cannot be reached the alert goes through.
        if self.dedup is not None:
            claim = self.dedup.claim(contract.ticker)
            if not claim.claimed:
                log.info(
                    "[%s] %s: not advised - %s",
                    asset,
                    setup,
                    claim.reason,
                )
                return claim.reason

        # Safety net for any setup that would quote an unreachable target:
        # a binary pays at most 100c, so a take profit above that can never be
        # filled.  Hold to expiry instead of sending a dead instruction.
        if candidate.tp_target is not None and candidate.tp_target >= MAX_PAYOUT_CENTS:
            log.warning(
                "[%s] %s: take profit %dc is above the %dc payout cap - holding to expiry",
                asset,
                setup,
                candidate.tp_target,
                MAX_PAYOUT_CENTS,
            )
            candidate.take_profit_cents = 0

        text = self.format_alert(asset, candidate, contract)
        if news_reason:
            text += f"\n⚠️ NEWS: {news_reason}"
        if filter_results:
            checks = " | ".join(f"{r.name}:{r.icon}" for r in filter_results)
            text += f"\nFilters: {checks}"
        await self._send(text)

        key = f"{asset}|{setup}|{contract.ticker}"
        self._fired_at[key] = now
        self._asset_last_alert[asset] = now
        # Keep only the last hour of alert times (the rolling risk window).
        cutoff = now - 3600.0
        times = [t for t in self._asset_alert_times.get(asset, []) if t >= cutoff]
        times.append(now)
        self._asset_alert_times[asset] = times
        # The alert also counts towards the per-window cap.
        self._count_window_alert(now)

        tp_target = candidate.tp_target
        tp_cents = candidate.take_profit_cents
        # The notes carry the reason of the alert - and, appended at the
        # end, the machine that fired it (P1-6).  The journal has no
        # column for that, and the markers the settlement looks for must
        # stay in front.
        base_notes = "; ".join(candidate.reasons)
        tag = node_tag(self.node_id)
        if tag:
            base_notes = f"{base_notes}; {tag}" if base_notes else tag
        alert = ActiveAlert(
            key=key,
            asset=asset,
            setup=setup,
            ticker=contract.ticker,
            direction=candidate.direction,
            entry_ask=candidate.entry_ask,
            max_entry=candidate.max_entry,
            tp_cents=tp_cents,
            tp_target=tp_target,
            target_price=candidate.target_price,
            close_time=contract.close_time,
            alerted_ts=now,
            minutes_left=candidate.minutes_left,
            notes=base_notes,
        )
        self._active[key] = alert

        if self.logbook:
            self.logbook.add_alert(
                {
                    "alert_ts": now,
                    "asset": asset,
                    "setup": setup,
                    "ticker": contract.ticker,
                    "target_price": candidate.target_price,
                    "direction": candidate.direction,
                    "entry_ask_cents": candidate.entry_ask,
                    "max_entry_cents": candidate.max_entry,
                    "tp_cents": candidate.take_profit_cents,
                    "tp_target_cents": tp_target,
                    "price_at_alert": candidate.price_at_alert,
                    "minutes_left": candidate.minutes_left,
                    "filters": "|".join(f"{r.name}={'ok' if r.passed else 'blocked'}" for r in filter_results),
                    "odds_at_alert": contract.yes_ask,
                    "notes": alert.notes,
                }
            )

        # The alert is on the book: it counts as an alert of the day.  The
        # open position itself is owned by the engine (``self._active``) -
        # the risk book is handed the exposure when it decides.
        self._risk.note_alert(now)
        # The depth of the book around the entry (P0-1).  It is captured
        # *after* the alert was sent and journalled and it runs in the
        # background: the measurement may never arrive, the alert must.
        self._schedule_depth(contract.ticker, asset, "entry", candidate.direction, now)
        return None

    # =================================================================
    # re-adopting the alerts of a previous process
    # =================================================================

    async def _market(
        self, ticker: str, now: float, ttl: float = 30.0
    ) -> Optional[Dict[str, Any]]:
        """
        The market payload of a ticker (read only, cached for a moment).

        Only ``GET /markets/{ticker}`` is used - the bot never talks to a
        trading endpoint.
        """
        if self.kalshi_client is None:
            return None
        cached = self._market_cache.get(ticker)
        if cached is not None and (now - cached[0]) < ttl:
            return cached[1]
        try:
            market = await self.kalshi_client.get_market(ticker)
        except Exception as exc:  # noqa: BLE001 - a lookup must never kill the loop
            if ticker not in self._market_failed:
                self._market_failed.add(ticker)
                log.warning("could not read the market %s: %s", ticker, exc)
            return None
        if not market:
            return None
        self._market_cache[ticker] = (now, market)
        return market

    def _series_ticker(self, asset: str) -> str:
        try:
            return str(self.config.asset(asset).get("kalshi_series", "") or "")
        except Exception:  # noqa: BLE001
            return ""

    async def claim_open_alerts(self, now: Optional[float] = None) -> Dict[str, int]:
        """
        Adopt the alerts that a previous process left open in the journal.

        The take profit and the settlement of an alert are handled by the
        process that fired it.  A restart in between left the journal row
        open forever, because the new process had no memory of the alert.
        Here the journal is read again and every open row is handled:

        * Kalshi has finalized the contract -> the official result is
          booked (outcome / pnl_cents / notes; the settlement_price column
          stays empty, it holds the price the bot read itself);
        * the contract is still running -> the alert is rebuilt and put back
          under watch, so the take profit and the expiry are handled again;
        * the contract expired but Kalshi has not finalized it yet -> nothing
          is written, the row is retried on the next call.

        The method is idempotent and safe to call as often as we like.
        """
        now = now if now is not None else self.clock()
        counts = {"settled": 0, "resumed": 0, "pending": 0}
        if self.logbook is None:
            return counts
        try:
            rows = unsettled_rows(self.logbook.path)
        except OSError as exc:
            log.warning("could not read the journal to claim open alerts: %s", exc)
            return counts

        pending: Dict[str, Dict[str, str]] = {}
        for row in rows:
            ticker = str(row.get("ticker", "") or "")
            if not ticker:
                continue
            key = f"{row.get('asset', '')}|{row.get('setup', '')}|{ticker}"
            if key in self._active:
                # Already under watch (claimed on an earlier call).
                await self._refresh_claim(ticker, now)
                continue
            market = await self._market(ticker, now)
            if not market:
                pending[ticker] = row
                counts["pending"] += 1
                continue
            status = str(market.get("status", "") or "").lower()
            result = str(market.get("result", "") or "").lower()
            contract = parse_contract(market, self._series_ticker(str(row.get("asset", ""))))
            close_time = contract.close_time or ticker_close_time(ticker)
            if status == "finalized" and result in ("yes", "no"):
                if self._book_official(row, market, now):
                    counts["settled"] += 1
                else:
                    pending[ticker] = row
                    counts["pending"] += 1
                continue
            if close_time and now >= close_time:
                # Expired, but Kalshi has not finalized it yet.  The official
                # result is the only thing we book for a claimed alert, so
                # wait for it instead of guessing.
                pending[ticker] = row
                counts["pending"] += 1
                continue
            self._resume_claim(row, contract, close_time)
            counts["resumed"] += 1
        self._claimed_pending = pending
        if any(counts.values()):
            log.info(
                "claimed open alerts: %s settled, %s resumed, %s waiting for Kalshi",
                counts["settled"], counts["resumed"], counts["pending"],
            )
        return counts

    def _is_live_ticker(self, ticker: str) -> bool:
        """
        Is this ticker the live window of one of the assets?

        The live contracts are updated in place by the websocket feed, so
        their prices are always fresher than a REST snapshot.  Writing a
        snapshot into one of them would overwrite those prices with older
        ones and break the take profit of the live alerts.
        """
        return any(
            live is not None and live.ticker == ticker
            for live in self.contracts.values()
        )

    async def _refresh_claim(self, ticker: str, now: float) -> None:
        """
        Keep the prices of an open alert fresh (the take profit needs them).

        A claimed alert keeps its own copy of the contract, so the refresh
        never touches a live contract.  An alert this process fired itself
        uses the contract of its ticker, but only when that ticker is not
        the live window of an asset - a live contract is kept up to date by
        the websocket feed and must not be overwritten.
        """
        contract = self._claim_contracts.get(ticker)
        if contract is None:
            contract = self._contract_by_ticker.get(ticker)
            if contract is None or self._is_live_ticker(ticker):
                return
        self._market_cache.pop(ticker, None)
        market = await self._market(ticker, now)
        if not market:
            return
        fresh = parse_contract(market, contract.series_ticker)
        # Only take over the prices the payload really carries.
        for field in ("yes_bid", "yes_ask", "no_bid", "no_ask", "last_price"):
            value = getattr(fresh, field)
            if value is not None:
                setattr(contract, field, value)
        contract.status = fresh.status

    def _resume_claim(self, row: Dict[str, str], contract: Contract, close_time: float) -> None:
        """Put a claimed alert back under watch."""
        fields = alert_fields(row, close_time)
        alert = ActiveAlert(claimed=True, **fields)
        if not alert.close_time:
            log.warning(
                "cannot resume %s: the close time of the contract is unknown",
                alert.ticker,
            )
            return
        self._active[alert.key] = alert
        # The claimed alert keeps its own copy of the contract: the live
        # contracts belong to the websocket feed.
        self._claim_contracts[alert.ticker] = contract
        # The alert already fired for this contract: never fire it twice.
        self._fired_at[alert.key] = alert.alerted_ts
        log.info(
            "resumed the open alert %s (%s/%s) - the bot restarted while it was live",
            alert.ticker, alert.asset, alert.setup,
        )

    def _book_official(self, row: Dict[str, str], market: Dict[str, Any], now: float) -> bool:
        """
        Book the official settlement of a claimed alert into the journal.

        Only ``outcome``, ``pnl_cents`` and ``notes`` are written: the
        settlement_price column holds the price the bot read itself and must
        not be mixed up with the official result.
        """
        if self.logbook is None:
            return False
        result = str(market.get("result", "") or "").lower()
        entry = 0
        try:
            entry = int(float(str(row.get("entry_ask_cents", "0") or 0)))
        except (TypeError, ValueError):
            entry = 0
        outcome = official_outcome(result, str(row.get("direction", "") or ""), entry)
        if outcome is None:
            return False
        final, pnl = outcome
        stamp = datetime.fromtimestamp(now).isoformat(timespec="seconds")
        notes = str(row.get("notes", "") or "").strip()
        note = (
            f"{OFFICIAL_SETTLEMENT_MARKER} {stamp} from Kalshi result={result} "
            "(finalized) - the bot was offline when the contract expired"
        )
        notes = f"{notes}; {note}" if notes else note
        # The settlement source travels with the row (P1-3).
        notes = _with_source_marker(notes, SETTLEMENT_SOURCE_OFFICIAL)
        self.logbook.update_alert(
            {
                "ticker": str(row.get("ticker", "") or ""),
                "alert_ts": str(row.get("alert_ts", "") or ""),
                "setup": str(row.get("setup", "") or ""),
            },
            {
                "outcome": final,
                "pnl_cents": "%.1f" % pnl,
                "notes": notes,
            },
        )
        # The claimed alert is closed: its P/L is booked (the journal row
        # was open when the book was seeded).  The P/L belongs to the day the
        # alert fired - that is the day the risk was taken, and it is the only
        # day a restart can still know about.
        self._risk.note_pnl(pnl, _alert_ts_of(row))
        log.info(
            "booked the official settlement of %s: %s (%.1fc)",
            row.get("ticker", ""), final, pnl,
        )
        return True

    # =================================================================
    # TP tracking and settlement
    # =================================================================
    async def check_open_alerts(self, now: Optional[float] = None) -> None:
        """
        Watch every open alert for its take-profit level and its settlement.

        Called from the same 1 second loop as ``tick``.
        """
        now = now if now is not None else self.clock()
        for key, alert in list(self._active.items()):
            contract = self._contract_by_ticker.get(alert.ticker)
            if alert.claimed:
                # A claimed alert keeps its own copy of the contract: the
                # REST refresh of a claimed alert must not disturb the live
                # contracts, which the websocket feed updates in place.  When
                # the claimed window is still the live window of its asset,
                # the live contract is the fresher price source and is used
                # read-only.
                live = self.contracts.get(alert.asset)
                if live is not None and live.ticker == alert.ticker:
                    contract = live
                else:
                    contract = self._claim_contracts.get(alert.ticker)
            elif contract is None:
                contract = self.contracts.get(alert.asset)
            if contract is None:
                continue

            # ---- take profit -------------------------------------------
            # The take profit comes first: a contract that just hit its
            # target must not also be told to close the position.
            if alert.tp_target and not alert.tp_hit:
                ask = contract.ask_for(alert.direction)
                if ask is not None and ask >= alert.tp_target:
                    alert.tp_hit = True
                    alert.outcome = "tp"
                    alert.pnl_cents = float(alert.tp_cents)
                    await self._send(self.format_tp_hit(alert, ask))
                    if self.logbook:
                        try:
                            self.logbook.update_alert(
                                {
                                    "ticker": alert.ticker,
                                    "alert_ts": alert.alerted_ts,
                                    "setup": alert.setup,
                                },
                                {
                                    "odds_at_tp": ask,
                                    "outcome": "tp",
                                    "pnl_cents": alert.tp_cents,
                                    # The exit is the settlement source of
                                    # this row (P1-3).
                                    "notes": _with_source_marker(
                                        alert.notes, SETTLEMENT_SOURCE_TP_EXIT
                                    ),
                                },
                            )
                        except OSError as exc:
                            # The journal could not be written right now (a
                            # reader had it open).  The settlement below writes
                            # the outcome anyway, so only the TP odds are lost.
                            log.warning("could not journal the take profit of %s: %s",
                                        alert.ticker, exc)
                    # The depth of the book around the exit (P0-1): what was
                    # on the book when the take profit was booked.  It is a
                    # measurement in the background, it cannot change the
                    # exit and it cannot hold up the loop.
                    self._schedule_depth(
                        alert.ticker, alert.asset, "exit", alert.direction, now
                    )

            # ---- advisory exit -----------------------------------------
            # The bot does not trade, so this is a reminder and nothing
            # else.  It is sent once per alert and never journalled.  It
            # runs after the take profit on purpose: a contract that just
            # hit its target is a winner, not a position to close.  It
            # stops at the close time: an expired contract is settled by
            # Kalshi and there is nothing left to close.
            await self._check_stop_advisory(alert, contract, now)

            # ---- settlement -------------------------------------------
            if now >= alert.close_time and not alert.settled:
                # A claimed alert (re-adopted from the journal) is settled
                # with the official Kalshi result, so the outcome of a bot
                # that was offline matches the one of a bot that watched the
                # contract to the end.  While Kalshi has not finalized the
                # market yet, nothing is written: the row stays open and is
                # retried (only after a long grace period does the bot fall
                # back to its own reading, and it says so in the notes).
                official = None
                official_pending = False
                official_note = ""
                fallback_note = ""
                if alert.claimed and self.kalshi_client is not None:
                    market = await self._market(alert.ticker, now)
                    if market:
                        status = str(market.get("status", "") or "").lower()
                        result = str(market.get("result", "") or "").lower()
                        if status == "finalized" and result in ("yes", "no"):
                            official = official_outcome(result, alert.direction, alert.entry_ask)
                    if official is None:
                        waited = now - alert.close_time
                        if waited < CLAIM_OFFICIAL_GRACE_S:
                            official_pending = True
                        else:
                            log.warning(
                                "Kalshi has not finalized %s after %.0f min - settling it "
                                "with the bot's own price",
                                alert.ticker, waited / 60.0,
                            )
                elif self.kalshi_client is not None and self._use_official_result():
                    # A live alert can be booked from Kalshi's own result as
                    # well (P2-1): the exchange settles the contract against
                    # its official reference price and finalizes the market
                    # within seconds of the close (measured: close + 7 s).
                    # Until it is finalized the alert stays open - the row
                    # is written when the answer arrives.
                    market = await self._market(alert.ticker, now, ttl=5.0)
                    if market:
                        status = str(market.get("status", "") or "").lower()
                        result = str(market.get("result", "") or "").lower()
                        if status == "finalized" and result in ("yes", "no"):
                            official = official_outcome(result, alert.direction, alert.entry_ask)
                            official_note = reference_note(
                                market, rule_for_asset(alert.asset)
                            )
                    if official is None:
                        waited = now - alert.close_time
                        if waited < self._official_grace_s():
                            official_pending = True
                        else:
                            log.warning(
                                "Kalshi has not finalized %s after %.0f s - settling it "
                                "with the bot's own price",
                                alert.ticker, waited,
                            )
                            fallback_note = (
                                "settled with the bot's own price - Kalshi had not "
                                "finalized the market in time"
                            )
                if official_pending:
                    # Not finalized yet: keep the alert open and try again.
                    continue
                # What the official source says about this asset - a
                # measurement that travels into the notes, never a
                # decision.  Empty when the client is off (the default).
                source_note = await self._official_source_note(alert.asset)
                series = self.series.get(alert.asset)
                settlement_price = None
                if series:
                    # The last price at or before the close is the settlement
                    # reference for this contract.
                    settlement_price = series.price_at_or_before(alert.close_time)
                    if settlement_price is None:
                        settlement_price = series.last_price()
                if settlement_price is not None and alert.target_price is not None:
                    won = (
                        settlement_price >= alert.target_price
                        if alert.direction.upper() == "YES"
                        else settlement_price < alert.target_price
                    )
                else:
                    won = None
                if alert.tp_hit:
                    final = "tp"
                    pnl = alert.pnl_cents
                elif official is not None:
                    final, pnl = official
                elif won is None:
                    final = "unknown"
                    pnl = None
                else:
                    final = "win" if won else "loss"
                    pnl = float(100 - alert.entry_ask) if won else float(-alert.entry_ask)
                alert.outcome = final
                alert.pnl_cents = pnl
                if self.logbook:
                    try:
                        updates = {
                            "odds_at_expiry": contract.yes_ask,
                            "outcome": final,
                            "pnl_cents": pnl,
                        }
                        if official is not None:
                            # The official result is booked.  The price the
                            # bot read itself does not decide the outcome
                            # here, so the two never get mixed up: it stays
                            # in its own column (a live alert) or out of it
                            # (a claimed alert, as before).
                            note = OFFICIAL_RESULT_NOTE
                            if official_note:
                                note = f"{note} - {official_note}"
                            if source_note:
                                note = f"{note} - {source_note}"
                            notes = str(alert.notes or "").strip()
                            notes = f"{notes}; {note}" if notes else note
                            # The row was booked from Kalshi's own result -
                            # unless the take profit closed it first, then the
                            # exit is the source of the row.
                            notes = _with_source_marker(
                                notes,
                                SETTLEMENT_SOURCE_TP_EXIT
                                if final == "tp" else SETTLEMENT_SOURCE_OFFICIAL,
                            )
                            updates["notes"] = notes
                            if not alert.claimed and settlement_price is not None:
                                # A live alert also knows the price the bot
                                # read itself.  It stays in its own column,
                                # so the gap to the official reference
                                # remains measurable (P0-2).
                                updates["settlement_price"] = settlement_price
                        else:
                            updates["settlement_price"] = settlement_price
                            notes = str(alert.notes or "").strip()
                            if alert.claimed:
                                note = (
                                    "settled with the bot's own price - Kalshi had not "
                                    "finalized the market in time"
                                )
                                if source_note:
                                    note = f"{note} - {source_note}"
                                notes = f"{notes}; {note}" if notes else note
                            elif fallback_note:
                                if source_note:
                                    fallback_note = f"{fallback_note} - {source_note}"
                                notes = (
                                    f"{notes}; {fallback_note}" if notes else fallback_note
                                )
                            elif source_note:
                                notes = f"{notes}; {source_note}" if notes else source_note
                            if final == "tp":
                                # The take profit closed the row (P1-3).
                                notes = _with_source_marker(notes, SETTLEMENT_SOURCE_TP_EXIT)
                            elif final in ("win", "loss"):
                                # The row was booked from the bot's own reading
                                # of the price at the close (P1-3).
                                notes = _with_source_marker(notes, SETTLEMENT_SOURCE_BOT)
                            if notes:
                                updates["notes"] = notes
                        self.logbook.update_alert(
                            {
                                "ticker": alert.ticker,
                                "alert_ts": alert.alerted_ts,
                                "setup": alert.setup,
                            },
                            updates,
                        )
                    except OSError as exc:
                        # The journal is busy (a reader has it open).  Keep the
                        # alert unsettled so the next tick writes it again -
                        # otherwise the outcome would stay "open" forever.
                        log.warning("could not journal the settlement of %s: %s",
                                    alert.ticker, exc)
                        continue
                alert.settled = True
                self._active.pop(key, None)
                # The position is closed: its P/L is booked.  The stake was
                # released with the position - the engine owns the open
                # positions and hands the exposure to the risk layer.
                if pnl is not None:
                    # The P/L belongs to the day the alert fired: the journal
                    # does not record when a position was closed, so the day of
                    # the alert is the only day that survives a restart.
                    self._risk.note_pnl(pnl, alert.alerted_ts)
                # The copy of a settled claim is not needed any more - but
                # only when no other open alert still watches the same
                # ticker (two setups can fire on one contract).
                if alert.claimed and not any(
                    other.ticker == alert.ticker for other in self._active.values()
                ):
                    self._claim_contracts.pop(alert.ticker, None)

    # =================================================================
    # status
    # =================================================================
    def status_lines(self) -> List[str]:
        """Lines used by the /status Telegram command."""
        lines: List[str] = []
        lines.append("Paused: " + ("YES" if self.paused() else "no"))
        for asset in self.assets:
            lines.append(f"\n<b>{self.asset_label(asset)}</b>")
            for setup in ("dip", "momentum", "fade"):
                state = "ON " if self.config.setup_enabled(asset, setup) else "off"
                lines.append(f"  {SETUP_LABELS.get(setup, setup)}: {state}")
            contract = self.contracts.get(asset)
            if contract:
                series = self.series.get(asset)
                price = series.last_price() if series is not None else None
                lines.append(f"  Contract: {contract.ticker}")
                lines.append(f"  Target: {contract.target_price}")
                lines.append(f"  YES ask: {contract.yes_ask}¢  NO ask: {contract.ask_for('NO')}¢")
                if price is not None:
                    lines.append(f"  Price: {price:.4f}")
        lines.append("\n<b>Filters</b>")
        for name in ("trend", "correlation", "dxy"):
            state = "ON " if self.config.filter_enabled(name) else "off"
            lines.append(f"  {name}: {state}")
        lines.append("\n<b>Key numbers</b>")
        for asset in self.assets:
            for alias in ("max_entry", "bounce_pct", "move_pct", "tp_cents", "dip_tp", "fade_cheap"):
                lines.append(f"  {asset}.{alias}: {self.config.describe_setting(asset, alias)}")
        return lines
