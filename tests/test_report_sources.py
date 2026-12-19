"""
Tests for the settlement source split in the P/L report.

Rows that were booked from Kalshi's own finalized result carry a note that
says so; every other win/loss row was settled from the bot's own reading of
the price at the close.  The report has to keep the two apart - and it must
never call a take profit a settlement.
"""

from __future__ import annotations

import csv
import json
from datetime import datetime

import pytest

from k15m.engine import Engine
from k15m.logbook import (
    HEADERS,
    OFFICIAL_RESULT_NOTE,
    OFFICIAL_SETTLEMENT_MARKER,
    Logbook,
)
from k15m.report import (
    build_json,
    build_report,
    build_telegram_report,
    format_caveats,
    settlement_source,
    summarize,
)


def _row(**kwargs):
    row = {key: "" for key in HEADERS}
    row.update({k: str(v) for k, v in kwargs.items()})
    return row


def _official_backfill_note(stamp="2026-12-13T17:35:50", result="no"):
    return (
        f"official settlement backfilled {stamp} from Kalshi result={result} "
        "(finalized) - the bot was offline when the contract expired"
    )


# ------------------------------------------------------------ the markers
def test_the_note_markers_are_the_ones_the_engine_writes():
    assert OFFICIAL_SETTLEMENT_MARKER == "official settlement backfilled"
    assert OFFICIAL_RESULT_NOTE == "settled with the official Kalshi result"


# ------------------------------------------------------- the source of a row
def test_a_backfilled_row_is_official():
    row = _row(outcome="loss", pnl_cents="-12.0",
               notes=_official_backfill_note())
    assert settlement_source(row) == "official"


def test_a_row_booked_while_the_bot_was_running_is_official():
    row = _row(outcome="win", pnl_cents="88.0",
               notes="price -0.2% vs target 1.0; " + OFFICIAL_RESULT_NOTE)
    assert settlement_source(row) == "official"


def test_a_row_the_bot_settled_itself_is_bot():
    row = _row(outcome="loss", pnl_cents="-12.0", settlement_price="1.0",
               notes="price -0.244% vs target 1.0")
    assert settlement_source(row) == "bot"


def test_a_take_profit_is_its_own_exit():
    """A tp row is not a settlement - not an official one and not a bot verdict."""
    row = _row(outcome="tp", pnl_cents="15.0", notes="price -0.244% vs target 1.0")
    assert settlement_source(row) == "tp_exit"


def test_a_take_profit_stays_an_exit_even_with_an_official_note():
    """The engine notes the official result of a contract that hit its tp first."""
    row = _row(outcome="tp", pnl_cents="15.0",
               notes="price -0.244% vs target 1.0; " + OFFICIAL_RESULT_NOTE)
    assert settlement_source(row) == "tp_exit"


def test_an_open_row_has_no_source():
    assert settlement_source(_row(outcome="")) == "none"
    assert settlement_source(_row(outcome="unknown")) == "none"


# --------------------------------------------------------------- the summary
def test_the_source_breakdown_counts_the_win_loss_rows_only():
    rows = [
        _row(outcome="loss", pnl_cents="-12.0", notes=_official_backfill_note()),
        _row(outcome="loss", pnl_cents="-10.0", notes="bot reading"),
        _row(outcome="win", pnl_cents="90.0", notes="bot reading"),
        _row(outcome="tp", pnl_cents="15.0", notes="bot reading"),
        _row(outcome="", notes="still open"),
    ]

    summary = summarize(rows)

    assert summary["by_source"]["official"]["rows"] == 1
    assert summary["by_source"]["official"]["losses"] == 1
    assert summary["by_source"]["official"]["wins"] == 0
    assert summary["by_source"]["official"]["pnl_cents"] == pytest.approx(-12.0)
    assert summary["by_source"]["bot"]["rows"] == 2
    assert summary["by_source"]["bot"]["wins"] == 1
    assert summary["by_source"]["bot"]["losses"] == 1
    assert summary["by_source"]["bot"]["pnl_cents"] == pytest.approx(80.0)
    # The take profit and the open row are in neither bucket.
    assert summary["by_source"]["official"]["rows"] + \
        summary["by_source"]["bot"]["rows"] == summary["closed"] - summary["counts"]["tp"]


# ---------------------------------------------------------------- the caveats
def test_without_official_rows_the_old_wording_stays():
    summary = summarize([_row(outcome="loss", pnl_cents="-10.0", notes="bot reading")])

    text = "\n".join(format_caveats(summary))

    assert "win/loss is the bot's own reading of the price at the close, not" in text
    assert "Kalshi official settlement (" not in text


def test_with_official_rows_the_win_loss_rows_are_explained_line_by_line():
    rows = [
        _row(outcome="loss", pnl_cents="-12.0", notes=_official_backfill_note()),
        _row(outcome="loss", pnl_cents="-10.0", notes="bot reading"),
    ]

    text = "\n".join(format_caveats(summarize(rows)))

    assert "Kalshi official settlement (1 rows): booked from" in text
    assert "the bot's own price reading at the close (1 rows):" in text
    assert "'tp' is the bot's own exit at the take-profit price, not a settlement" in text
    # The one line that covered everything is gone.
    assert "win/loss is the bot's own reading of the price at the close, not" not in text


def test_the_report_shows_the_source_breakdown():
    rows = [
        _row(outcome="loss", pnl_cents="-12.0", notes=_official_backfill_note()),
        _row(outcome="loss", pnl_cents="-10.0", notes="bot reading"),
    ]

    text = build_report(rows)

    assert "== By settlement source (win/loss rows) ==" in text
    assert "official" in text
    assert "bot" in text


# ------------------------------------------------------------------ telegram
def test_the_telegram_report_splits_the_two_sources():
    rows = [
        _row(alert_ts="1797000000", outcome="loss", pnl_cents="-12.0",
             notes=_official_backfill_note()),
        _row(alert_ts="1797000100", outcome="loss", pnl_cents="-10.0", notes="bot reading"),
    ]

    text = build_telegram_report(rows)

    assert "1 from Kalshi's official settlement" in text
    assert "1 from the bot's own price reading" in text
    assert "'tp' is the bot's own exit, not a settlement" in text


def test_the_telegram_report_keeps_the_old_line_without_official_rows():
    rows = [_row(alert_ts="1797000000", outcome="loss", pnl_cents="-10.0", notes="bot reading")]

    text = build_telegram_report(rows)

    assert "win/loss is the bot's own price reading, not Kalshi's official settlement." in text


# ---------------------------------------------------------------------- json
def test_the_json_says_where_every_row_came_from():
    rows = [
        _row(outcome="loss", pnl_cents="-12.0", notes=_official_backfill_note()),
        _row(outcome="tp", pnl_cents="15.0", notes="bot reading"),
        _row(outcome="loss", pnl_cents="-10.0", notes="bot reading"),
    ]

    payload = json.loads(build_json(rows))

    assert [alert["source"] for alert in payload["alerts"]] == ["official", "tp_exit", "bot"]
    assert payload["summary"]["by_source"]["official"]["rows"] == 1


# ------------------------------------------------------- the engine's note
def test_the_engine_note_is_byte_identical(config, tmp_path):
    """The note text must not change - old journal rows are detected by it.

    Since 2026-12-19 the note is followed by the settlement source of the
    row (``src=official``).  The sentence itself stays byte identical: a
    row that was written before the marker existed is still detected by it.
    """
    logbook = Logbook(tmp_path / "alerts.csv")
    logbook.add_alert({
        "alert_ts": 1_797_135_300.0,
        "asset": "eth",
        "setup": "fade",
        "ticker": "KXETH15M-26DEC120300-00",
        "direction": "YES",
        "entry_ask_cents": 12,
        "notes": "price -0.31% vs target 1460.95",
    })
    engine = Engine(config=config, logbook=logbook, contracts={}, series={})
    now = 1_797_169_550.0
    row = {"ticker": "KXETH15M-26DEC120300-00", "alert_ts": "1797135300.0",
           "setup": "fade", "direction": "YES", "entry_ask_cents": "12",
           "notes": "price -0.31% vs target 1460.95"}

    assert engine._book_official(row, {"result": "no"}, now) is True

    with logbook.path.open("r", newline="", encoding="utf-8") as fh:
        booked = list(csv.DictReader(fh))
    stamp = datetime.fromtimestamp(now).isoformat(timespec="seconds")
    assert booked[0]["notes"] == (
        "price -0.31% vs target 1460.95; "
        f"official settlement backfilled {stamp} from Kalshi result=no "
        "(finalized) - the bot was offline when the contract expired; "
        "src=official"
    )
    assert booked[0]["outcome"] == "loss"
    assert booked[0]["pnl_cents"] == "-12.0"
    assert booked[0]["settlement_price"] == ""
