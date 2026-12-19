"""
Is this bot ready to place real orders? (P0-5)

The answer today is **no**, and this module says so in a way a machine can
check: ``python -m k15m.readiness`` exits non-zero while any of the P0 items
of the risk list is still open.  The gate fails closed - a missing check is an
open item, never a silent pass.

Two things live here.

**The P0 items.**  Each one carries its status, the evidence behind that
status and what would close it.  The evidence is read from the repository and
from the configuration where that is possible, so the report cannot drift
away from the code it describes.

**The seam of "taking it live".**  The bot only advises.  Trading is not a
switch that gets flipped: it is a whole new path - placing orders, knowing
what was filled, tracking positions and money, reconciling real fills.
:data:`LIVE_TRADING_REQUIREMENTS` lists what has to exist before the first
live cent, so that "just turn on trading" cannot be mistaken for a small
change.

    python -m k15m.readiness
    python -m k15m.readiness --json
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

#: The status of an item that blocks the gate.
OPEN = "open"

#: The status of an item that is done.
CLOSED = "closed"

#: The status of an item that is partly done - it does not block the gate,
#: but it carries a caveat.
PARTIAL = "partial"


@dataclass
class P0Item:
    """One item of the P0 risk list."""

    id: str
    title: str
    status: str
    evidence: str
    closes_when: str
    caveat: str = ""

    @property
    def blocking(self) -> bool:
        return self.status == OPEN

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "evidence": self.evidence,
            "closes_when": self.closes_when,
            "caveat": self.caveat,
            "blocking": self.blocking,
        }


@dataclass
class Requirement:
    """One thing that has to exist before the bot may trade."""

    name: str
    description: str
    exists: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "exists": self.exists,
        }


#: What "taking it live" needs on top of what the bot has today.
LIVE_TRADING_REQUIREMENTS: List[Requirement] = [
    Requirement(
        name="order placement",
        description=(
            "a client that may place, replace and cancel orders.  The client of "
            "this bot refuses every trading endpoint on purpose "
            "(k15m/kalshi.py, _assert_read_only), so this is new code, not a "
            "configuration."
        ),
    ),
    Requirement(
        name="fill confirmation",
        description=(
            "the price, the size and the time of every fill.  The journal of "
            "today records what the bot *advised*, never what was filled."
        ),
    ),
    Requirement(
        name="order book depth",
        description=(
            "the size that was available at the price.  The depth capture "
            "(k15m/depth.py) writes it into its own sidecar for the alerts "
            "that are fired from now on, but the alerts of the past have none "
            "and the take profit is still booked from the target price, so a "
            "take profit cannot be verified for the sample that exists "
            "(P0-1)."
        ),
    ),
    Requirement(
        name="position and order tracking",
        description=(
            "the open book of the account: what is open, what is pending, what "
            "was cancelled.  The bot tracks its own alerts, which is not the "
            "same thing as the account's positions."
        ),
    ),
    Requirement(
        name="funds and margin",
        description=(
            "the balance of the account and the capital that is reserved for "
            "the open positions, and a rule for what happens when it is not "
            "there."
        ),
    ),
    Requirement(
        name="pre-trade risk limits",
        description=(
            "the limits of k15m/risk.py with numbers in them: single trade, "
            "open exposure, daily loss circuit breaker."
        ),
    ),
    Requirement(
        name="a journal of real fills",
        description=(
            "the 21 columns of the alert journal describe a paper model.  A "
            "live journal has to hold the order, the fill and the fee."
        ),
    ),
    Requirement(
        name="reconciliation against real fills",
        description=(
            "the reconciliation compares the journal with Kalshi's official "
            "results.  A live account has to be reconciled against the "
            "exchange's own fills and positions, not against a price reading."
        ),
    ),
    Requirement(
        name="idempotency and an audit trail",
        description=(
            "a restart must not place an order twice, and every order has to "
            "leave a trace of who asked for it and why."
        ),
    ),
    Requirement(
        name="a sandbox run",
        description=(
            "the whole path has to run against the sandbox first, with a "
            "reconciliation of the sandbox fills, before a single live cent "
            "is at risk."
        ),
    ),
]


# --------------------------------------------------------------- the evidence

def _package_dir() -> Path:
    return Path(__file__).resolve().parent


def _repo_root() -> Path:
    return _package_dir().parent


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def recorder_writes_depth() -> bool:
    """
    Does the recorder write the order book depth?

    The ``market`` record holds the top of the book and the volume.  If a
    depth field ever shows up there, P0-1 can be closed - so this is read
    from the source instead of being asserted.
    """
    source = _read(_package_dir() / "replay.py")
    if not source:
        return False
    has_quote = '"yes_bid"' in source and '"yes_ask"' in source
    has_depth = any(
        token in source
        for token in ('"depth"', '"orderbook"', '"order_book"', '"levels"', '"ask_size"')
    )
    return has_quote and has_depth


def journal_has_depth_column() -> bool:
    """Does the alert journal carry a depth column?"""
    from .logbook import HEADERS

    return any("depth" in name for name in HEADERS)


def depth_sidecar_exists() -> bool:
    """
    Is the depth of the book captured at all?

    Since the depth capture was added the book is read around every entry and
    every take profit and written to its own file (k15m/depth.py).  This does
    *not* close P0-1: the journal keeps its 21 columns, so the alerts of the
    past have no depth, and the take profit is still booked from the target
    price instead of from a fill that the depth confirms.
    """
    source = _read(_package_dir() / "depth.py")
    if not source:
        return False
    return "orderbook" in source and "DepthRecorder" in source


def fee_model_exists() -> bool:
    """Is the official fee model implemented?"""
    return (_package_dir() / "fees.py").exists()


def risk_limits(config_path: Optional[Path] = None) -> Dict[str, Optional[int]]:
    """The limits of the configuration - what is on and what is off."""
    from .risk import RiskLimits

    path = Path(config_path) if config_path else _repo_root() / "config.yaml"
    try:
        from .config import Config

        config = Config.load(str(path), settings=None)
        risk_config = config.get("risk", {}) or {}
    except Exception:  # noqa: BLE001 - a broken config is "no limits"
        risk_config = {}
    limits = RiskLimits.from_config(risk_config)
    return {
        "max_trade_cents": limits.max_trade_cents,
        "max_open_exposure_cents": limits.max_open_exposure_cents,
        "max_total_exposure_cents": limits.max_total_exposure_cents,
        "max_daily_loss_cents": limits.max_daily_loss_cents,
        "max_daily_alerts": limits.max_daily_alerts,
    }


def trading_endpoints_are_refused() -> bool:
    """Does the client still refuse every trading endpoint?"""
    source = _read(_package_dir() / "kalshi.py")
    if not source:
        return False
    return "_assert_read_only" in source


# ------------------------------------------------------------------ the items

def evaluate(
    config_path: Optional[Path] = None,
    journal_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    The state of the P0 list.

    The status of the items that can be checked against the repository is
    derived from the repository; the rest carries its evidence in the text.
    """
    limits = risk_limits(config_path)
    limits_on = [name for name, value in limits.items() if value is not None]
    # The item is only closed when *all* the limits that were decided are
    # really on.  One number alone is not a risk control: a daily loss
    # limit without a trade size, an exposure cap or an alert cap still
    # lets one position be the whole book.
    decided_limits = tuple(limits)
    limits_complete = all(limits[name] is not None for name in decided_limits)
    depth = recorder_writes_depth()
    sidecar = depth_sidecar_exists()

    items: List[P0Item] = [
        P0Item(
            id="P0-1",
            title="the take profit is a model fill",
            status=CLOSED if depth else OPEN,
            evidence=(
                "the recorder writes the top of the book (yes_bid/yes_ask/"
                "no_bid/no_ask) and the volume, but no order book levels, so "
                "the size that was available at the target price is unknown.  "
                "The journal books a take profit at exactly the target price "
                "the alert asked for (k15m/engine.py, the take profit branch "
                "of check_open_alerts).  k15m/provenance.py can label every "
                "row with the fill model it used, but that label lives in the "
                "sidecar columns - the live journal does not carry it yet."
                + (
                    "  The depth of the book is now captured in its own file "
                    "(k15m/depth.py): it is read around every entry and every "
                    "take profit and the reconciliation can say whether the "
                    "exit was fillable.  The journal keeps its 21 columns, so "
                    "the alerts of the past carry no depth at all."
                    if sidecar
                    else ""
                )
            ),
            closes_when=(
                "the recorder writes the depth of the traded side and the take "
                "profit is booked from a depth check instead of from the "
                "target price."
            ),
            caveat=(
                "the label can make the assumption visible, it does not make "
                "the fill real."
                + (
                    "  The depth capture only measures the alerts that were "
                    "fired after it was switched on, and it does not change "
                    "the way the take profit is booked."
                    if sidecar
                    else ""
                )
            ),
        ),
        P0Item(
            id="P0-2",
            title="the settlement reference is not the one the bot reads",
            status=OPEN,
            evidence=(
                "the crypto series settle against the CF Benchmarks RTI while "
                "the bot reads the Pyth crypto feed; the metals settle against "
                "Metal.Index.1OZGOLD/USD and Metal.Index.SILVER/USD while the "
                "bot reads Metal.XAU/USD and Metal.XAG/USD (k15m/"
                "provenance.py).  The reconciliation measures the basis gap "
                "(0.16% median, 1.70% max over the samples that were "
                "reconciled) against a price move of 0.1% - 0.35% that the "
                "setups react to.  In the window that was reconciled, 3 of 29 "
                "settled trades were booked the other way round by the bot "
                "(-300c)."
            ),
            closes_when=(
                "the journal books Kalshi's official result instead of the "
                "bot's own reading, and the basis gap is measured over a "
                "sample that is big enough to act on."
            ),
            caveat=(
                "the journal books Kalshi's own result since 2026-12-19 "
                "(settlement.use_official_result is on), so a new row is "
                "settled on the verdict of the exchange and not on the bot's "
                "reading - the rows of the past still carry the bot's reading "
                "(the reconciliation of 301 rows over 299 contracts: 74 "
                "agree, 3 disagree, -300c).  The price FEED the bot reads is "
                "still not the reference the exchange settles against, and "
                "that half is still open.  The official sources themselves do "
                "exist and are served by Kalshi (the CF Benchmarks REST "
                "passthrough and the cfbenchmarks_value / pyth_value websocket "
                "channels) - a client for them exists (k15m/official.py) but it "
                "is off by default and has never been run against a live feed: "
                "it needs the Kalshi API key of the account, an entitlement "
                "for the CF passthrough and the paid Pyth feed ($1,000 a month)."
            ),
        ),
        P0Item(
            id="P0-3",
            title="the fees eat the positive expectation",
            status=CLOSED if fee_model_exists() else OPEN,
            evidence=(
                "k15m/fees.py implements the official quadratic fee schedule "
                "with the balance grid of a direct member ($0.0001) and of a "
                "non-direct member ($0.01) and reproduces the 42 points of "
                "the official price table.  Over the baseline sample of 86 "
                "alerts the fees are 169.31c (direct) or 235.00c (non-direct) "
                "against a booked +465c - and -4.31c / -70.00c against the "
                "official settlement."
            ),
            closes_when=(
                "the fees are part of every number the bot reports - done, the "
                "measurement is implemented and tested."
            ),
            caveat=(
                "the strategy is not proven by this: after the fees the "
                "baseline sample is a loss, and the sample is far below the "
                "30 alerts / 3 days a threshold change needs."
            ),
        ),
        P0Item(
            id="P0-4",
            title="there is no money and no risk control",
            status=CLOSED if limits_complete else OPEN,
            evidence=(
                "k15m/risk.py implements the limits (single trade, open "
                "exposure per asset and in total, daily loss circuit breaker, "
                "daily alert cap), the engine consults it before an alert is "
                "sent and the journal can be replayed through it.  "
                + (
                    "the limits that are on: "
                    + ", ".join(
                        f"{name}={value}c"
                        for name, value in limits.items()
                        if value is not None
                    )
                    + "."
                    if limits_on
                    else "No limit has a number: every limit is off."
                )
                + (
                    "  All five limits that were decided are on."
                    if limits_complete
                    else "  NOT all the decided limits are on: missing "
                    + ", ".join(
                        name for name in decided_limits if limits[name] is None
                    )
                    + " - the item stays open until every one of them has a "
                    "number."
                )
                + "  They were decided on 2026-12-17 from 366 closed alerts "
                "over 6 trading days and written into config.yaml; the "
                "replay of that sample is what they were measured with "
                "(python -m k15m.risk --logbook <journal.csv> --config "
                "config.yaml)."
            ),
            closes_when=(
                "the numbers are decided and written into config.yaml, and the "
                "replay shows what they would have done to the sample."
            ),
            caveat=(
                (
                    "the values are IN-SAMPLE: they describe those six days, "
                    "not the next one.  The daily breaker at -150c blocked 47 "
                    "alerts of the sample whose own P/L was -71c and narrowed "
                    "the worst day from -241c to -170c; the day still ends "
                    "below -150c because the alert that trips the breaker is "
                    "still open and can lose more.  The bot still does not "
                    "trade (P0-5): these limits only decide what may be "
                    "advised."
                    if limits_complete
                    else
                    "the mechanism exists, the values do not - not every "
                    "limit has been authorized yet."
                )
            ),
        ),
        P0Item(
            id="P0-5",
            title="'only advise' and 'trade for real' are two different things",
            status=OPEN,
            evidence=(
                "the client refuses every trading endpoint on purpose"
                + (
                    "" if trading_endpoints_are_refused() else " - NO, the guard is missing!"
                )
                + ".  There is no order path, no fill, no position and no "
                "funds bookkeeping anywhere in this project."
            ),
            closes_when=(
                "the order path exists, runs against the sandbox and is "
                "reconciled against the exchange's own fills."
            ),
            caveat=(
                "this is not a defect that can be fixed: it is a project.  The "
                "requirements are listed below."
            ),
        ),
    ]

    open_items = [item for item in items if item.blocking]
    return {
        "items": [item.as_dict() for item in items],
        "open": len(open_items),
        "open_ids": [item.id for item in open_items],
        "ready": not open_items,
        "limits": limits,
        "requirements": [req.as_dict() for req in LIVE_TRADING_REQUIREMENTS],
        "journal": str(journal_path) if journal_path else "",
    }


def format_report(report: Dict[str, Any]) -> List[str]:
    """The readiness report as a text block."""
    lines: List[str] = [
        "== Readiness for real trading (read only) ==",
        "",
    ]
    for item in report["items"]:
        mark = {"open": "OPEN  ", "closed": "closed", "partial": "partial"}[item["status"]]
        lines.append(f"[{mark}] {item['id']}  {item['title']}")
        lines.append(f"          why : {item['evidence']}")
        lines.append(f"          ends: {item['closes_when']}")
        if item["caveat"]:
            lines.append(f"          note: {item['caveat']}")
        lines.append("")
    lines.append("== What taking it live needs ==")
    for requirement in report["requirements"]:
        lines.append(f"  - {requirement['name']}: {requirement['description']}")
    lines.append("")
    if report["ready"]:
        lines.append("VERDICT: ready - no P0 item is open.")
    else:
        lines.append(
            f"VERDICT: not ready - {report['open']} P0 item(s) open "
            f"({', '.join(report['open_ids'])})."
        )
    return lines


# ---------------------------------------------------------------------- cli

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check whether this bot may trade for real (read only, fails closed)."
    )
    parser.add_argument("--config", default=None,
                        help="path of the config file (default: the one of the repository)")
    parser.add_argument("--journal", default=None,
                        help="path of the alert journal (default: logs/alerts.csv)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = parser.parse_args(argv)

    config_path = Path(args.config) if args.config else None
    journal_path = Path(args.journal) if args.journal else None
    report = evaluate(config_path=config_path, journal_path=journal_path)

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        for line in format_report(report):
            print(line)
    # The gate fails closed: a non-zero exit while a P0 item is open.
    return 0 if report["ready"] else 1


if __name__ == "__main__":
    sys.exit(main())
