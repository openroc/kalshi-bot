"""
Command line entry point.

    python -m k15m.main --mode live          # the real thing
    python -m k15m.main --mode paper         # live feeds, alerts only printed
    python -m k15m.main --mode replay --replay logs/session.jsonl
    python -m k15m.main --mode demo          # write a synthetic session file
    python -m k15m.main --mode probe         # diagnose the feeds
    python -m k15m.main --mode report        # P/L report from the CSV journal

The bot only reads market data and sends Telegram messages.  There is no
trading code path anywhere in this project.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional

from .alt import build_alt_feeds, describe_sources
from .config import Config
from .depth import DEFAULT_DEPTH_CSV, DepthRecorder
from .dedup import build_dedup
from .engine import Engine
from .kalshi import KalshiClient, KalshiStream, MarketBook, ContractManager
from .logbook import Logbook
from .logrotate import (
    RotatingTextStream,
    install_stderr_rotation,
    rotate_if_oversized,
)
from .macro import ComexProvider, DxyProvider, EconomicCalendar
from .node import alert_enabled, resolve_node_id
from .official import OfficialReferenceClient
from .pyth import PythFeed
from .replay import (
    Recorder,
    ReplayDriver,
    load_events,
    synthesize_session,
)
from .settings_store import FILTER_ALIASES, SETUP_ALIASES, SETTING_ALIASES, SettingsStore

log = logging.getLogger("k15m.main")

try:  # optional dependency, only needed for the .env file
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # noqa: BLE001
    pass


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


def _chat_ids(config: Optional[Config] = None) -> set:
    """
    Collect the chat ids that may run commands.

    ``telegram.allowed_chat_ids_env`` in config.yaml lists the environment
    variables to read (comma separated).  ``TELEGRAM_EXTRA_CHAT_IDS`` is
    always read as well, so extra recipients can be added without touching
    the config file.
    """
    env_names = ["TELEGRAM_CHAT_ID", "TELEGRAM_EXTRA_CHAT_IDS"]
    if config is not None:
        configured = str(config.get("telegram.allowed_chat_ids_env", "") or "")
        names = [name.strip() for name in configured.replace(";", ",").split(",") if name.strip()]
        if names:
            env_names = names + [name for name in env_names if name not in names]
    ids = set()
    for env_name in env_names:
        raw = os.getenv(env_name, "")
        for part in str(raw).replace(";", ",").split(","):
            part = part.strip()
            if part:
                try:
                    ids.add(int(part))
                except ValueError:
                    log.warning("ignoring non-numeric chat id %r in %s", part, env_name)
    return ids


def _make_telegram(config: Config, dry_run: bool):
    if dry_run:
        return None
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        log.warning("TELEGRAM_BOT_TOKEN is not set - alerts will only be logged locally")
        return None
    ids = _chat_ids(config)
    if not ids:
        log.warning("TELEGRAM_CHAT_ID is not set - alerts will only be logged locally")
        return None
    from .telegram import TelegramClient

    return TelegramClient(
        token=token,
        chat_ids=ids,
        parse_mode=str(config.get("telegram.parse_mode", "HTML")),
        enabled=bool(config.get("telegram.enabled", True)),
    )


# ------------------------------------------------------------- telegram cmds
def build_command_handler(engine: Engine, config: Config, settings: SettingsStore, logbook: Logbook):
    """Build the async handler for the Telegram commands (owner chat only)."""

    async def handler(args: List[str], ctx: Dict[str, Any]) -> None:
        command = ctx.get("command", "")
        chat_id = ctx.get("chat_id")
        tg = engine.telegram
        if tg is None:
            return

        async def reply(text: str) -> None:
            await tg.send(text, chat_id=chat_id)

        if command == "/status":
            lines = engine.status_lines()
            await reply("<b>Status</b>\n" + "\n".join(lines))
            return

        if command == "/help":
            await reply(
                "<b>Commands</b>\n"
                "/status - setups, filters and current numbers\n"
                "/toggle &lt;asset&gt; &lt;setup|filter&gt; &lt;on|off&gt;\n"
                "/set &lt;asset&gt; &lt;setting&gt; &lt;value&gt;\n"
                "/pause - stop all alerts\n"
                "/resume - start alerts again\n"
                "/alerts - last alerts from the journal\n"
                "/pnl - P/L report from the journal\n\n"
                f"Assets: {', '.join(engine.assets)}\n"
                f"Setups: {', '.join(SETUP_ALIASES.values())}\n"
                f"Filters: {', '.join(FILTER_ALIASES.values())}\n"
                f"Settings: {', '.join(sorted(SETTING_ALIASES))}"
            )
            return

        if command == "/pause":
            settings.set_paused(True)
            await reply("⏸ Alerts paused. Use /resume to start again.")
            return

        if command == "/resume":
            settings.set_paused(False)
            await reply("▶️ Alerts resumed.")
            return

        if command == "/alerts":
            rows = logbook.recent(8)
            if not rows:
                await reply("No alerts yet.")
                return
            lines = []
            for row in rows:
                lines.append(
                    f"{row.get('alert_ts_iso', '')} {row.get('asset', '')}/{row.get('setup', '')} "
                    f"{row.get('direction', '')} {row.get('entry_ask_cents', '')}c "
                    f"-> {row.get('outcome', '') or 'open'}"
                )
            await reply("<b>Recent alerts</b>\n" + "\n".join(lines))
            return

        if command == "/pnl":
            from .report import build_telegram_report

            text = build_telegram_report(logbook.recent(200))
            await reply(text)
            return

        if command == "/toggle":
            if len(args) < 3:
                await reply("Usage: /toggle &lt;asset&gt; &lt;setup|filter&gt; &lt;on|off&gt;")
                return
            asset = args[0].lower()
            what = args[1].lower()
            state = args[2].lower()
            if state not in ("on", "off"):
                await reply("The state must be 'on' or 'off'.")
                return
            enabled = state == "on"
            if what in SETUP_ALIASES:
                setup = SETUP_ALIASES[what]
                if asset not in engine.assets:
                    await reply(f"Unknown asset '{asset}'. Known: {', '.join(engine.assets)}")
                    return
                # A setup that is switched off in config.yaml cannot be
                # enabled from Telegram - say so instead of lying.
                if enabled and not config.setup_cfg(asset, setup).get("enabled", False):
                    await reply(
                        f"{asset} · {setup} is disabled in config.yaml. "
                        "Set 'enabled: true' for that setup in the config file and restart."
                    )
                    return
                settings.set_setup_state(asset, setup, enabled)
                await reply(f"{asset} · {setup} is now {'ON' if enabled else 'OFF'}.")
                return
            if what in FILTER_ALIASES:
                name = FILTER_ALIASES[what]
                settings.set_filter_state(name, enabled)
                await reply(f"Filter {name} is now {'ON' if enabled else 'OFF'}.")
                return
            await reply(f"Unknown setup/filter '{what}'.")
            return

        if command == "/set":
            if len(args) < 3:
                await reply("Usage: /set &lt;asset&gt; &lt;setting&gt; &lt;value&gt;\n"
                            f"Settings: {', '.join(sorted(SETTING_ALIASES))}")
                return
            asset = args[0].lower()
            alias = args[1].lower()
            raw = args[2]
            if asset not in engine.assets:
                await reply(f"Unknown asset '{asset}'. Known: {', '.join(engine.assets)}")
                return
            if alias not in SETTING_ALIASES:
                await reply(f"Unknown setting '{alias}'.\nSettings: {', '.join(sorted(SETTING_ALIASES))}")
                return
            try:
                value: Any = float(raw) if ("." in raw or "e" in raw.lower()) else int(raw)
            except ValueError:
                await reply(f"'{raw}' is not a number.")
                return
            settings.set_value(asset, alias, value)
            await reply(f"{asset} · {alias} = {value} (saved).")
            return

        await reply("Unknown command. Try /help.")

    return handler


# ------------------------------------------------------------------- live
def _archive_previous_run(journal_path: str, config: Config) -> List[Dict[str, str]]:
    """
    Move the rows of the last run into ``logs/archive/`` before the bot starts.

    The journal of a running bot then holds the alerts of *this* run only, so
    the P/L report is not mixed with the rows of an older era (which ran
    under different rules).  The archive has the same 21 columns, so every
    read-only tool can read it.

    A failure here is logged but never stops the bot: the alerts matter more
    than a clean journal.

    The archived rows are returned so the risk layer can be seeded with them.
    They are gone from the journal, so without them a restart would start the
    day at zero P/L and zero alerts - and a daily loss limit that a restart
    resets is not a limit.
    """
    if not bool(config.get("logging.archive_on_start", True)):
        log.info("the archive-on-start is switched off (logging.archive_on_start)")
        return []

    include_open = bool(config.get("logging.archive_include_open", True))
    archive_dir = str(config.get("logging.archive_dir", "") or "").strip() or None

    try:
        from .archive import archive_previous_run

        result = archive_previous_run(
            journal_path, archive_dir=archive_dir, include_open=include_open,
        )
    except Exception as exc:  # noqa: BLE001
        log.error(
            "could not archive the journal of the previous run (%s): %s - "
            "the report of this run will contain the older rows as well",
            journal_path, exc,
        )
        return []

    if result.get("skipped"):
        log.info("no rows of a previous run to archive (%s)", journal_path)
        return []

    log.info(
        "archived %d row(s) of the previous run -> %s",
        result.get("archived", 0), result.get("archive"),
    )
    archived_rows = _read_archived_rows(result.get("archive"))
    open_rows = int(result.get("open", 0) or 0)
    if open_rows:
        if include_open:
            log.warning(
                "%d alert(s) were still open and moved into the archive as well - "
                "they are not settled by the bot (check them with: "
                "python -m k15m.reconcile --logbook %s)",
                open_rows, result.get("archive"),
            )
        else:
            log.info(
                "%d alert(s) of the previous run were still open - they stay in "
                "the journal and are settled after the restart",
                open_rows,
            )
    return archived_rows


def _read_archived_rows(archive_path) -> List[Dict[str, str]]:
    """The rows of the archive file that was just written (empty on error)."""
    if not archive_path:
        return []
    try:
        from .archive import read_rows

        return read_rows(archive_path)
    except Exception as exc:  # noqa: BLE001 - seeding must never stop the bot
        log.warning("could not read the archived rows (%s): %s", archive_path, exc)
        return []


def _rotate_stale_depth_file(path: str) -> None:
    """
    Move a depth sidecar of an older build out of the way.

    The recorder refuses to write into a file whose header is not the one of
    this build: a row written under a shorter header would be read in the
    wrong columns.  Without this the capture would simply stop working after
    an upgrade, and nobody would notice until the reconciliation had no depth
    any more.

    The old file is *moved*, not deleted: the samples it holds are the only
    record of the book of those alerts.  A failure here is logged and does not
    stop the bot - the depth is a measurement, not an alert.
    """
    from .depth import DEPTH_COLUMNS

    target = Path(path)
    try:
        if not target.exists() or target.stat().st_size == 0:
            return
        with target.open("r", newline="", encoding="utf-8") as fh:
            header = fh.readline().strip()
    except OSError as exc:
        log.warning("could not read the header of %s: %s", target, exc)
        return

    if header == ",".join(DEPTH_COLUMNS):
        return

    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    archive_dir = target.parent / "archive"
    moved = archive_dir / f"depth-through-{stamp}.csv"
    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
        counter = 1
        while moved.exists():
            moved = archive_dir / f"depth-through-{stamp}-{counter}.csv"
            counter += 1
        os.replace(target, moved)
    except OSError as exc:
        log.warning(
            "could not move the depth sidecar %s aside (%s) - the recorder will "
            "not write into a file of an older build",
            target, exc,
        )
        return
    log.info(
        "the depth sidecar %s has the columns of an older build - it was moved "
        "to %s and a new one is started",
        target, moved,
    )


async def run_live(args: argparse.Namespace) -> int:
    import aiohttp

    settings = SettingsStore(args.settings)
    config = Config.load(args.config, settings=settings)
    dry_run = args.dry_run or args.mode == "paper"
    journal_path = args.logbook or str(config.get("logging.alerts_csv", "logs/alerts.csv"))

    # Only a real live run owns the journal.  Paper mode writes to the same
    # file, so archiving there would take the journal away from the bot that
    # is really running.
    if not dry_run:
        archived_rows = _archive_previous_run(journal_path, config)
    else:
        archived_rows = []

    logbook = Logbook(journal_path)
    telegram = _make_telegram(config, args.dry_run)

    # The depth of the book (P0-1).  It is off until the configuration asks
    # for it: the capture writes its own file, it never touches the journal
    # and it never changes an alert.
    depth_cfg = config.section("depth")
    depth_enabled = bool(depth_cfg.get("enabled", False))
    depth_path = str(
        depth_cfg.get("csv") or config.get("logging.depth_csv", DEFAULT_DEPTH_CSV)
    )
    depth_recorder = DepthRecorder(depth_path, enabled=depth_enabled) if depth_enabled else None
    if depth_recorder is not None:
        # A sidecar of an older build is moved aside, so the capture keeps
        # working after an upgrade instead of refusing every write.
        _rotate_stale_depth_file(depth_path)

    # Which machine is this (P1-6)?  The name goes into every alert and
    # into the notes of the journal row.  It is taken from the
    # environment (``K15M_NODE_ID``), from ``node.id`` or from the
    # hostname - never from the shared config.yaml, because both machines
    # read the same config and would then have the same name.
    node_id = resolve_node_id(config)
    may_alert = alert_enabled(config)
    # The shared place that keeps the two boxes from alerting the same
    # contract twice (P1-6).  It is off unless the configuration asks for
    # it, and it fails open.
    dedup = build_dedup(config, node_id=node_id)

    engine = Engine(
        config=config,
        settings=settings,
        telegram=telegram,
        logbook=logbook,
        dry_run=dry_run,
        depth_recorder=depth_recorder,
        archived_rows=archived_rows,
        node_id=node_id,
        alert_enabled=may_alert,
        dedup=dedup,
    )
    log.info(
        "this machine is node %s%s",
        node_id or "-",
        "" if may_alert else " (muted: it records, but it does not alert)",
    )
    if dedup is not None:
        log.info("the de-duplication of the second box is on (%s)",
                 type(dedup).__name__)
    else:
        log.info("the de-duplication of the second box is off")

    # The recorder can be switched on from config.yaml (logging section).
    record_path = args.record
    if not record_path and config.get("logging.record_while_live", False):
        record_path = str(config.get("logging.record_file", "logs/session.jsonl"))
    # The recording is rotated by size (P1-5): a file that is never
    # rotated fills the disk of a machine that runs for weeks.
    record_max_mb = float(config.get("logging.record_max_mb", 64) or 64)
    record_backups = int(config.get("logging.record_backups", 3) or 3)
    recorder = (
        Recorder(
            record_path,
            max_bytes=int(record_max_mb * 1024 * 1024),
            max_backups=record_backups,
        )
        if record_path
        else None
    )

    async with aiohttp.ClientSession() as session:
        # ---------------- price feeds --------------------------------
        # Two drivers: "pyth" reads the Pyth feeds (they need a Pyth API
        # key and, since 2026-07-31, a paid entitlement for the index
        # feeds), "alt" reads the same prices from public alternative
        # markets (see k15m/alt.py and docs/price-source-replacement.md).
        feeds: Dict[str, Any] = {}
        pyth_cfg = config.section("pyth")
        source_cfg = config.section("price_source")
        driver = str(source_cfg.get("driver", "pyth") or "pyth").lower()
        stale_after_s = float(source_cfg.get("stale_after_s", pyth_cfg.get("stale_after_s", 90)) or 90)
        if driver == "alt":
            alt_feeds, _alt_sources = build_alt_feeds(
                source_cfg,
                list(engine.assets),
                stale_after_s=stale_after_s,
                on_price=None,
                history_dir=str(args.data_dir),
                history_max_rows=int(pyth_cfg.get("history_max_rows", 200_000)),
                history_max_age_s=float(pyth_cfg.get("history_max_age_s", 48 * 3600)),
            )
            if recorder is not None:
                # The recording says which vendor every price came from.
                names = {asset: feed.source_name for asset, feed in alt_feeds.items()}

                def _record_alt(a: str, ts: float, price: float, _names=names) -> None:
                    recorder.pyth(a, ts, price, source=_names.get(a))

                for feed in alt_feeds.values():
                    feed.on_price = _record_alt
            feeds.update(alt_feeds)
            log.info("the price source is %s: %s", driver, ", ".join(sorted(feeds)))
        else:
            transport = str(pyth_cfg.get("transport", "lazer_ws"))
            api_key = os.getenv("PYTH_API_KEY") or pyth_cfg.get("api_key")
            for asset in engine.assets:
                asset_cfg = config.asset(asset)
                feed = PythFeed(
                    asset=asset,
                    pyth_cfg=asset_cfg.get("pyth", {}) or {},
                    rest_base=str(pyth_cfg.get("hermes_rest", "https://hermes.pyth.network/v2")),
                    stale_after_s=float(pyth_cfg.get("stale_after_s", 90)),
                    rest_poll_interval_s=float(pyth_cfg.get("rest_poll_interval_s", 5)),
                    transport=transport,
                    api_key=api_key,
                    on_price=(lambda a, ts, price: recorder.pyth(a, ts, price)) if recorder else None,
                    history_file=str(Path(args.data_dir) / f"price_{asset}.csv"),
                    history_max_rows=int(pyth_cfg.get("history_max_rows", 200_000)),
                    history_max_age_s=float(pyth_cfg.get("history_max_age_s", 48 * 3600)),
                )
                feeds[asset] = feed
        for asset, feed in feeds.items():
            engine.series[asset] = feed.series
            await feed.start(session)
        engine.feeds = feeds

        # ---------------- Kalshi -------------------------------------
        kalshi_cfg = config.section("kalshi")
        client = KalshiClient(kalshi_cfg, session)
        book = MarketBook()
        stream = KalshiStream(client, book)
        # The engine needs the client to settle the alerts that a previous
        # process left open (read only: GET /markets/{ticker}).
        engine.kalshi_client = client

        # The official reference sources (the CF Benchmarks values of the
        # crypto series and the Pyth metal indices - both served by Kalshi
        # itself).  They are off until the configuration asks for them:
        # with the switch off no socket is opened and no request is made.
        official = OfficialReferenceClient(
            config.section("official"),
            session=session,
            kalshi_client=client,
            assets=engine.assets,
        )
        engine.official = official
        await official.start()

        # Reachability preflight: say up front when this host cannot reach
        # Kalshi, instead of leaving the user with silent alerts later.
        # It runs in the background so the startup stays instant.
        async def _kalshi_preflight() -> None:
            reason = await client.preflight()
            if reason:
                log.warning(
                    "Kalshi API unreachable from this host: %s. "
                    "Alerts cannot fire until the market feed works - use a VPS outside "
                    "mainland China or set kalshi.proxy (e.g. http://127.0.0.1:7890).",
                    reason,
                )
            else:
                log.info(
                    "Kalshi API reachable from this host%s",
                    f" (via proxy {client.proxy})" if client.proxy else "",
                )

        asyncio.create_task(_kalshi_preflight())
        # The engine watches the market feed too (a dead Kalshi feed means
        # no contracts, so no alerts at all).
        engine.kalshi_attached = True
        managers: Dict[str, ContractManager] = {}
        for asset in engine.assets:
            manager = ContractManager(
                asset=asset,
                series_ticker=str(config.asset(asset).get("kalshi_series", "")),
                client=client,
                book=book,
                poll_interval_s=float(kalshi_cfg.get("poll_interval_s", 3)),
                discovery_interval_s=float(kalshi_cfg.get("discovery_interval_s", 20)),
            )
            managers[asset] = manager
            await manager.start()
        await stream.start()

        # ---------------- macro providers ----------------------------
        macro: Dict[str, Any] = {}
        if config.filter_enabled("dxy") or config.get("filters.dxy.enabled"):
            macro["dxy"] = DxyProvider(config.filter_cfg("dxy"), session)
        if config.get("news_calendar.enabled"):
            macro["calendar"] = EconomicCalendar(config.get("news_calendar", {}), session)
        if config.get("comex.enabled"):
            macro["comex"] = ComexProvider(config.get("comex", {}), session)
        engine.macro = macro

        # ---------------- telegram commands --------------------------
        if telegram:
            if may_alert:
                await telegram.start_polling(
                    build_command_handler(engine, config, settings, logbook)
                )
                if not dry_run:
                    await telegram.send(
                        "🟢 <b>kalshi15m-alerts is online.</b>\n"
                        "Alerts only - the bot never places trades.\n"
                        f"Node: {node_id}\n"
                        "/status for the current setup, /help for commands."
                    )
            else:
                # A muted machine does not poll for commands either: two
                # long polls with the same token fight each other (and
                # Telegram answers the second one with a conflict).
                log.info(
                    "node %s is muted - no commands are polled and no alert is sent",
                    node_id or "?",
                )

        # ---------------- main loop ----------------------------------
        interval = float(config.get("loop_interval_s", 1.0))
        last_macro = 0.0
        last_claim = 0.0
        errors = 0
        log.info("running in %s mode (interval %.1fs)", "paper" if dry_run else "live", interval)
        try:
            while True:
                now = time.time()
                try:
                    for asset, manager in managers.items():
                        if manager.current:
                            engine.set_contract(asset, manager.current)
                            # The recorder needs the Kalshi quote as well:
                            # a replay that only knows the price cannot
                            # evaluate the entry filters.  The recorder
                            # itself drops a snapshot that did not change.
                            if recorder:
                                recorder.market(asset, manager.current)
                        engine.kalshi_status[asset] = manager.status_reason
                    engine.kalshi_error = client.last_error
                    tickers = {m.ticker for m in managers.values() if m.current}
                    if tickers:
                        stream.set_subscriptions(tickers)

                    # Mark the evaluation point in the recording.  It goes
                    # after the market snapshots of this pass and before the
                    # evaluation, so a replay sees exactly the quotes that
                    # are on screen right now.
                    #
                    # The prices go with it: the recorder samples the feed
                    # to one tick per second, so without them a replay
                    # would decide on a price that is up to a second older
                    # than the one used here.  The snapshot is written
                    # after the evaluation, because the engine freezes the
                    # prices of the pass while it evaluates - the marker
                    # then carries exactly the numbers the decision was
                    # made on.
                    await engine.tick(now)
                    if recorder:
                        recorder.tick(now, engine.price_snapshot())
                    await engine.check_open_alerts(now)
                    await engine.check_health(now)

                    # Alerts a previous process left open in the journal:
                    # settled with the official result when the contract is
                    # over, watched again when it is still running.  Cheap
                    # enough to retry every minute (the journal is small and
                    # the market payload is cached).
                    if (now - last_claim) > 60:
                        last_claim = now
                        await engine.claim_open_alerts(now)

                    if macro and (now - last_macro) > 60:
                        last_macro = now
                        for name, provider in macro.items():
                            try:
                                await provider.refresh()
                            except Exception as exc:  # noqa: BLE001
                                log.debug("macro refresh %s failed: %s", name, exc)
                    errors = 0
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    # One bad evaluation must never take the whole bot down.
                    errors += 1
                    log.exception("error in the evaluation loop (%d in a row)", errors)
                    if errors >= 10:
                        log.error("10 consecutive loop errors - sleeping 30s before retrying")
                        await asyncio.sleep(30)
                        errors = 0

                await asyncio.sleep(interval)
        except (KeyboardInterrupt, asyncio.CancelledError):
            log.info("shutting down")
        finally:
            for manager in managers.values():
                await manager.stop()
            await stream.stop()
            await official.stop()
            for feed in feeds.values():
                await feed.stop()
            if telegram:
                await telegram.close()
            if recorder:
                recorder.close()
    return 0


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


# ------------------------------------------------------------------- main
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


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    args.mode = _resolve_mode(args)
    # Before the logging is set up: the console handler of ``logging`` binds
    # the standard error that is there when it is created (P1-5).
    _install_stderr_rotation(args)
    _setup_logging(args.log_level, *_log_file_settings(args))

    if args.mode == "demo":
        return run_demo(args)
    if args.mode == "probe":
        return asyncio.run(_probe(args))
    if args.mode == "report":
        return run_report(args)
    if args.mode == "replay":
        if not args.replay:
            print("--replay FILE is required in replay mode", file=sys.stderr)
            return 2
        return asyncio.run(run_replay(args))
    return asyncio.run(run_live(args))


if __name__ == "__main__":
    raise SystemExit(main())
