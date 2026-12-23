"""
The live run: the assembly of the bot.

Everything that is needed for a real run lives here - the feeds, the Kalshi
client, the engine, the Telegram commands and the main loop.  The module has
no argument parsing of its own (that is in ``k15m.cli``) and it never trades:
it only reads market data and sends messages.

    from .live import run_live
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .alt import build_alt_feeds
from .config import Config
from .depth import DEFAULT_DEPTH_CSV, DepthRecorder
from .dedup import build_dedup
from .engine import Engine
from .kalshi import ContractManager, KalshiClient, KalshiStream, MarketBook
from .logbook import Logbook
from .macro import ComexProvider, DxyProvider, EconomicCalendar
from .node import alert_enabled, resolve_node_id
from .official import OfficialReferenceClient
from .pyth import PythFeed
from .replay import Recorder
from .settings_store import FILTER_ALIASES, SETUP_ALIASES, SETTING_ALIASES, SettingsStore

log = logging.getLogger("k15m.main")


# ------------------------------------------------------------------ helpers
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
