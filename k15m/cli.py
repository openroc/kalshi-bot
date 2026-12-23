"""
The command line surface: arguments, logging and the offline modes.

The live run lives in ``k15m.live``, the dispatcher in ``k15m.main``.  This
module owns the parser, the logging setup (console plus the rotating log
file) and the modes that do not need a running bot: ``demo``, ``probe``,
``report`` and ``replay``.

    from .cli import build_parser, run_report
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

from .alt import build_alt_feeds, describe_sources
from .config import Config
from .engine import Engine
from .kalshi import KalshiClient
from .logbook import Logbook
from .logrotate import (
    RotatingTextStream,
    install_stderr_rotation,
    rotate_if_oversized,
)
from .pyth import PythFeed
from .replay import (
    ReplayDriver,
    load_events,
    synthesize_session,
)
from .settings_store import SettingsStore

log = logging.getLogger("k15m.main")


# ------------------------------------------------------------------ helpers
def _setup_logging(
    level: str,
    log_file: Optional[str] = None,
    max_bytes: int = 5_000_000,
    backups: int = 3,
) -> None:
    """
    Console logging, plus a rotating log file when one is configured.

    Without Telegram the alerts only exist in this log, so the file makes
    them easy to tail (``Get-Content logs/bot.log -Wait``) and keeps the
    history when the console is closed.
    """
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # basicConfig does nothing when the root logger already has handlers
    # (pytest, for instance), so set the level explicitly.
    logging.getLogger().setLevel(getattr(logging, level.upper(), logging.INFO))
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)

    if not log_file:
        return
    try:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            path, maxBytes=max(int(max_bytes), 0) or None, backupCount=max(int(backups), 0),
            encoding="utf-8",
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
        )
        logging.getLogger().addHandler(handler)
    except OSError as exc:  # noqa: BLE001
        log.warning("could not open the log file %s: %s", log_file, exc)


# ----------------------------------------------------------------- replay
async def run_replay(args: argparse.Namespace) -> int:
    settings = SettingsStore(args.settings)
    config = Config.load(args.config, settings=settings)
    logbook = Logbook(args.logbook or str(config.get("logging.alerts_csv", "logs/alerts.csv")))

    class _Printer:
        async def send(self, text: str, chat_id: Optional[int] = None) -> bool:
            print(text)
            print("-" * 60)
            return True

    engine = Engine(
        config=config,
        settings=settings,
        telegram=_Printer(),
        logbook=logbook,
        dry_run=False,
    )
    events = load_events(args.replay)
    log.info("replaying %d events from %s", len(events), args.replay)
    driver = ReplayDriver(engine, events)
    fired = await driver.run()
    log.info("replay finished: %d alerts (%d evaluations, %s mode)",
             len(fired), driver.evaluations, driver.mode)
    if driver.legacy_evaluations:
        log.warning(
            "%d evaluations came from a part of the recording without tick "
            "markers - those were made before the recorder wrote them, and "
            "their entry prices can differ from the live run.",
            driver.legacy_evaluations,
        )
    if driver.mode == "legacy":
        log.warning(
            "this recording has no tick markers - it was made before the "
            "recorder wrote them.  A legacy replay evaluates on every "
            "recorded event, so the entry prices can differ from the live "
            "run.  Record a new session to get an exact replay.",
        )
    if driver.ticks_without_prices:
        log.error(
            "%d tick markers carry no prices - they were made before the "
            "recorder wrote them.  Those passes are decided on the "
            "one-second sample in the file instead of on the price the "
            "live bot used, so an alert can sit one tick earlier or later.  "
            "This replay is NOT exact.",
            driver.ticks_without_prices,
        )
    if driver.malformed_prices:
        log.error(
            "%d price payloads could not be read - the recording is damaged "
            "or was written by a different version.  This replay is NOT exact.",
            driver.malformed_prices,
        )
    enabled = engine.enabled_filters()
    if enabled:
        log.warning(
            "the filters %s are enabled - a replay rebuilds their inputs "
            "from the sampled price series, so they can disagree with the "
            "live run.",
            ", ".join(enabled),
        )
    print(f"\nreplay finished: {len(fired)} alerts, journal at {logbook.path}")
    return 0


# ------------------------------------------------------------------- demo
def run_demo(args: argparse.Namespace) -> int:
    path = Path(args.replay or "logs/demo_session.jsonl")
    synthesize_session(path, windows=args.windows)
    print(f"wrote a synthetic session to {path}")
    print(f"replay it with:  python -m k15m.main --mode replay --replay {path}")
    return 0


# ------------------------------------------------------------------ probe
async def _probe(args: argparse.Namespace) -> int:
    """Print what each feed returns - used to debug connectivity."""
    import aiohttp

    config = Config.load(args.config, settings=None)
    async with aiohttp.ClientSession() as session:
        source_cfg = config.section("price_source")
        driver = str(source_cfg.get("driver", "pyth") or "pyth").lower()
        if driver == "alt":
            feeds, _sources = build_alt_feeds(
                source_cfg,
                list(config.asset_names),
                stale_after_s=float(source_cfg.get("stale_after_s", 90) or 90),
            )
            print("price source: alt")
            for line in describe_sources(feeds):
                print(" ", line)
            for feed in feeds.values():
                await feed.start(session)
            await asyncio.sleep(12)
            for line in describe_sources(feeds):
                print(" ", line)
            for feed in feeds.values():
                await feed.stop()
        else:
            for asset in config.asset_names:
                pyth_cfg = config.section("pyth")
                feed = PythFeed(
                    asset=asset,
                    pyth_cfg=config.asset(asset).get("pyth", {}) or {},
                    rest_base=str(pyth_cfg.get("hermes_rest", "https://hermes.pyth.network/v2")),
                    transport=str(pyth_cfg.get("transport", "lazer_ws")),
                    api_key=os.getenv("PYTH_API_KEY"),
                )
                meta = await feed.resolve_meta(session)
                print(f"[{asset}] pyth meta: {meta.symbol if meta else None} "
                      f"hermes={meta.hermes_id[:16] if meta else '-'} "
                      f"lazer={meta.lazer_id if meta else '-'} expo={meta.exponent if meta else '-'}")

        client = KalshiClient(config.section("kalshi"), session)
        for asset in config.asset_names:
            series = str(config.asset(asset).get("kalshi_series", ""))
            markets = await client.get_markets(series, status="open", limit=5)
            print(f"[{asset}] kalshi {series}: {len(markets)} open markets")
            for market in markets[:5]:
                print("   ", market.get("ticker"), "|", market.get("title"), "|",
                      "yes_bid", market.get("yes_bid"), "yes_ask", market.get("yes_ask"),
                      "| close", market.get("close_time"))
    return 0


# ------------------------------------------------------------------ report
def run_report(args: argparse.Namespace) -> int:
    """
    Print the P/L report from the CSV journal.

    Read only: no feed, no Telegram, no trading.  It is a separate process,
    so it can be run while the bot is running - the bot keeps writing the
    journal and the report reads whatever is in there at that moment.
    """
    from .report import build_json, build_report, filter_rows, read_journals

    path = args.logbook
    if not path:
        try:
            config = Config.load(args.config, settings=None)
        except FileNotFoundError:
            config = None
        if config is not None:
            path = str(config.get("logging.alerts_csv", "logs/alerts.csv"))
        else:
            path = "logs/alerts.csv"

    # Several journals can be given ("a.csv,b.csv") - e.g. an archived era
    # next to the live journal.  They are merged by alert time.
    paths = [part.strip() for part in str(path).split(",") if part.strip()]
    rows = read_journals(paths)
    rows = filter_rows(rows, since=args.since, until=args.until)
    if args.json:
        print(build_json(rows, limit=args.limit))
    else:
        print(build_report(rows, limit=args.limit, with_caveats=not args.no_caveats))
    return 0


# ------------------------------------------------------------------- args
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Kalshi 15-minute metals alert bot (alerts only).")
    parser.add_argument("--mode", default=None,
                        choices=["live", "paper", "replay", "demo", "probe", "report"],
                        help="live = real feeds, paper = real feeds but no Telegram, "
                             "replay = recorded file, demo = write a synthetic session, "
                             "probe = print feed diagnostics, "
                             "report = P/L report from the CSV journal "
                             "(default: the 'mode' value from config.yaml)")
    parser.add_argument("--config", default="config.yaml", help="path to config.yaml")
    parser.add_argument("--settings", default="data/settings.json", help="path to the runtime settings file")
    parser.add_argument("--logbook", default=None,
                        help="path of the CSV alert journal (default: logging.alerts_csv "
                             "from config.yaml). Several journals: 'a.csv,b.csv' - they are "
                             "merged by alert time and the source is shown per row.")
    parser.add_argument("--replay", default=None, help="session file to replay (or to write in demo mode)")
    parser.add_argument("--record", default=None, help="write the raw feed to this JSONL file while running")
    parser.add_argument("--data-dir", default="data", help="folder for price history and settings")
    parser.add_argument("--dry-run", action="store_true", help="never send Telegram messages")
    parser.add_argument("--windows", type=int, default=3, help="number of windows in demo mode")
    parser.add_argument("--limit", type=int, default=None,
                        help="report mode: only show the last N alerts in the detail table")
    parser.add_argument("--since", default=None,
                        help="report mode: only alerts at or after this timestamp "
                             "(ISO like 2026-12-12T17:50 or epoch seconds)")
    parser.add_argument("--until", default=None,
                        help="report mode: only alerts at or before this timestamp")
    parser.add_argument("--json", action="store_true", help="report mode: print JSON instead of text")
    parser.add_argument("--no-caveats", action="store_true", help="report mode: omit the caveat block")
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--log-file", default=None,
                        help="rotating log file (default: logging.log_file from config.yaml; "
                             "empty string keeps the console only)")
    return parser


def _resolve_mode(args: argparse.Namespace) -> str:
    """The run mode: --mode wins, otherwise the 'mode' key from config.yaml."""
    if args.mode:
        return args.mode
    try:
        config = Config.load(args.config, settings=None)
    except FileNotFoundError:
        log.warning("config file %s not found - falling back to live mode", args.config)
        return "live"
    mode = str(config.get("mode", "live") or "live").strip().lower()
    if mode not in ("live", "paper", "replay", "demo", "probe", "report"):
        log.warning("unknown mode %r in %s - using live", mode, args.config)
        return "live"
    return mode


# --------------------------------------------------------------- log files
def _stderr_rotation_settings(args: argparse.Namespace) -> tuple:
    """
    Where the standard error of the process goes when it is a file (P1-5).

    Under launchd the standard error of the process is written into
    ``logs/bot.stderr.log`` and launchd never rotates it - that file was
    22.2 MB and growing on 2026-12-19.  The bot writes it into a file of
    its own instead and rotates it by size.

    The console is left alone: a run in a terminal still prints to the
    terminal.
    """
    path = "logs/bot.stderr.log"
    max_bytes = 5 * 1_000_000
    backups = 3
    try:
        config = Config.load(args.config, settings=None)
    except Exception:  # noqa: BLE001 - logging must never stop the bot
        config = None
    if config is not None:
        path = str(config.get("logging.stderr_file", path) or "")
        max_bytes = int(config.get("logging.stderr_max_mb", 5) or 5) * 1_000_000
        backups = int(config.get("logging.stderr_backups", 3) or 0)
    return path, max_bytes, backups


def _install_stderr_rotation(args: argparse.Namespace) -> Optional[RotatingTextStream]:
    """
    Put the standard error of the process into a rotating file.

    Only when the standard error is not a terminal: a run in a terminal
    keeps its console.  The file that is already there is *moved* aside
    when it is too big - it is never truncated.
    """
    try:
        if sys.stderr is None or sys.stderr.isatty():
            return None
    except (AttributeError, ValueError):
        return None
    path, max_bytes, backups = _stderr_rotation_settings(args)
    if not path:
        return None
    try:
        rotate_if_oversized(path, max_bytes)
        stream = install_stderr_rotation(path, max_bytes=max_bytes, backups=backups)
    except OSError as exc:  # noqa: BLE001
        print(f"could not open the stderr log {path}: {exc}", file=sys.__stderr__)
        return None
    log.info("the standard error goes into %s (rotated at %d bytes, %d backups)",
             path, max_bytes, backups)
    return stream


def _log_file_settings(args: argparse.Namespace) -> tuple:
    """
    Where the rotating log file goes.

    The CLI wins over config.yaml; an empty value means "console only".
    """
    log_file = args.log_file
    max_bytes = 5 * 1_000_000
    backups = 3
    if log_file is None:
        try:
            config = Config.load(args.config, settings=None)
        except Exception:  # noqa: BLE001 - logging must never stop the bot
            config = None
        if config is not None:
            log_file = str(config.get("logging.log_file", "") or "") or None
            max_bytes = int(config.get("logging.log_max_mb", 5) or 5) * 1_000_000
            backups = int(config.get("logging.log_backups", 3) or 0)
    return log_file, max_bytes, backups


__all__ = [
    "build_parser",
    "run_demo",
    "run_report",
    "run_replay",
    "_install_stderr_rotation",
    "_log_file_settings",
    "_resolve_mode",
    "_setup_logging",
    "_stderr_rotation_settings",
]
