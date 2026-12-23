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

The work is split into three modules: ``k15m.cli`` owns the arguments, the
logging and the offline modes (demo, probe, report, replay), ``k15m.live``
owns the assembly of the running bot and this module dispatches between
them.  The old names are re-exported here, so ``from k15m.main import ...``
keeps working.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import List, Optional

from .cli import (
    _install_stderr_rotation,
    _log_file_settings,
    _probe,
    _resolve_mode,
    _setup_logging,
    _stderr_rotation_settings,
    build_parser,
    run_demo,
    run_report,
    run_replay,
)
from .live import (
    _archive_previous_run,
    _chat_ids,
    _make_telegram,
    _read_archived_rows,
    _rotate_stale_depth_file,
    build_command_handler,
    run_live,
)

log = logging.getLogger("k15m.main")

try:  # optional dependency, only needed for the .env file
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # noqa: BLE001
    pass


# ------------------------------------------------------------------- main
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
