"""
What is missing for the bot to see everything it should see?  (P2-2)

The bot needs a few keys and a few doors open.  This script says which of
them are open - **without ever printing a secret**.  A key is reported as
"set" or "not set", never as a value, not even a part of one.

    python scripts/diagnose_sources.py
    python scripts/diagnose_sources.py --probe --ticker KXETH15M-26DEC191200-00

The exit code is 0 when nothing that is needed is missing, 1 when
something is missing.  The list of what is missing is in the output, so
the script can be used in a check without anybody having to read it.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:  # the .env file is optional
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # noqa: BLE001
    pass

from k15m.config import Config  # noqa: E402


#: Every secret the bot may use.  ``needed_for`` says what it buys.
SECRETS = [
    ("PYTH_API_KEY", "the Pyth websocket feed (the prices of the bot)"),
    ("KALSHI_API_KEY_ID", "the signed Kalshi requests and the websocket handshake"),
    ("KALSHI_PRIVATE_KEY", "the signed Kalshi requests"),
    ("KALSHI_BEARER_TOKEN", "the signed Kalshi requests"),
    ("TELEGRAM_BOT_TOKEN", "the alerts themselves"),
    ("TELEGRAM_CHAT_ID", "the alerts themselves"),
    ("KALSHI_PROXY", "the route to Kalshi from a machine that needs one"),
]

#: The switches of the configuration that decide what the bot can see.
SWITCHES = [
    ("settlement.use_official_result", "the journal is booked from Kalshi's own result"),
    ("official.enabled", "the official reference sources (CF Benchmarks, Pyth)"),
    ("depth.enabled", "the depth of the book around every entry and exit"),
    ("logging.record_while_live", "the raw recording (the replay)"),
    ("dedup.enabled", "the second box does not alert the same contract twice"),
]


def _secret_state(name: str) -> Dict[str, Any]:
    """Is the secret there?  Never *what* it is."""
    value = os.getenv(name, "")
    present = bool(value.strip())
    return {
        "name": name,
        "present": present,
        # The length is a hint that a wrong value was pasted in - it is not
        # the value itself.
        "length": len(value.strip()) if present else 0,
    }


def _probe_kalshi(ticker: str, proxy: str = "") -> Dict[str, Any]:
    """
    Can this machine read a market from Kalshi?

    The public endpoint needs no key, so this answers the question that
    matters for the official settlement: does the machine reach Kalshi at
    all, and does the answer come back finalized?
    """
    import urllib.error
    import urllib.request

    url = f"https://external-api.kalshi.com/trade-api/v2/markets/{ticker}"
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(url, headers={"User-Agent": "k15m-diagnose/1.0"})
    try:
        with opener.open(request, timeout=40) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": f"HTTP {exc.code}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    market = payload.get("market") or {}
    return {
        "ok": True,
        "status": market.get("status"),
        "result": market.get("result"),
        "ticker": market.get("ticker", ticker),
    }


def diagnose(config_path: str = "config.yaml", probe_ticker: str = "") -> Dict[str, Any]:
    """The state of every door - no secret in it."""
    secrets = [_secret_state(name) for name, _ in SECRETS]
    try:
        config = Config.load(config_path, settings=None)
    except Exception as exc:  # noqa: BLE001
        config = None
        config_error = str(exc)
    else:
        config_error = ""
    switches = []
    for path, meaning in SWITCHES:
        try:
            value = config.get(path, None) if config is not None else None
        except Exception:  # noqa: BLE001
            value = None
        switches.append({"path": path, "on": bool(value), "value": value,
                         "meaning": meaning})
    probe = _probe_kalshi(probe_ticker, os.getenv("KALSHI_PROXY", "")) if probe_ticker else {}
    missing = [item["name"] for item in secrets if not item["present"]]
    return {
        "secrets": secrets,
        "switches": switches,
        "config_error": config_error,
        "probe": probe,
        "missing": missing,
    }


def format_report(report: Dict[str, Any]) -> List[str]:
    lines: List[str] = ["== The keys (presence only, never a value) =="]
    for item, (_name, meaning) in zip(report["secrets"], SECRETS):
        mark = "set    " if item["present"] else "NOT SET"
        extra = f" ({item['length']} characters)" if item["present"] else ""
        lines.append(f"  [{mark}] {item['name']}{extra} - {meaning}")
    lines.append("")
    lines.append("== The switches of the configuration ==")
    for item in report["switches"]:
        mark = "on " if item["on"] else "off"
        lines.append(f"  [{mark}] {item['path']} - {item['meaning']}")
    if report.get("config_error"):
        lines.append("")
        lines.append(f"  the configuration could not be read: {report['config_error']}")
    if report.get("probe"):
        lines.append("")
        lines.append("== A live market from Kalshi ==")
        if report["probe"].get("ok"):
            lines.append(
                f"  {report['probe'].get('ticker')}: status={report['probe'].get('status')} "
                f"result={report['probe'].get('result')}"
            )
            lines.append("  the official settlement of this machine is readable")
        else:
            lines.append(f"  the market could not be read: {report['probe'].get('error')}")
    lines.append("")
    if report["missing"]:
        lines.append("MISSING: " + ", ".join(report["missing"]))
    else:
        lines.append("Every key that the bot may use is set.")
    return lines


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="what is missing for the bot")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--probe", action="store_true",
                        help="read a market from Kalshi (no key needed)")
    parser.add_argument("--ticker", default="",
                        help="the contract to read (with --probe)")
    args = parser.parse_args(argv)
    ticker = args.ticker
    if args.probe and not ticker:
        print("--probe needs a --ticker", file=sys.stderr)
        return 2
    report = diagnose(args.config, ticker)
    print("\n".join(format_report(report)))
    return 1 if report["missing"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
