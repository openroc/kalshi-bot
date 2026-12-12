"""The read-only P/L report over the alert journal."""

from __future__ import annotations

import csv
import json

import pytest

from k15m.logbook import HEADERS, Logbook
from k15m.report import (
    build_json,
    build_report,
    build_telegram_report,
    outcome_of,
    read_rows,
    summarize,
)


def _row(**kwargs):
    row = {key: "" for key in HEADERS}
    row.update({k: str(v) for k, v in kwargs.items()})
    return row


def _journal(tmp_path, rows):
    path = tmp_path / "alerts.csv"
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=HEADERS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return path


def test_read_rows_of_a_missing_file_is_empty(tmp_path):
    assert read_rows(tmp_path / "nothing.csv") == []


def test_read_rows_returns_the_journal_rows(tmp_path):
    path = _journal(tmp_path, [
        _row(alert_ts_iso="2026-12-12T13:00:00", asset="btc", setup="fade",
             ticker="KXBTC15M-1", direction="NO", entry_ask_cents=13,
             tp_target_cents=28, outcome="tp", pnl_cents=15),
    ])

    rows = read_rows(path)

    assert len(rows) == 1
    assert rows[0]["asset"] == "btc"
    assert rows[0]["pnl_cents"] == "15"


def test_outcome_of_maps_the_journal_vocabulary():
    assert outcome_of({"outcome": "tp"}) == "tp"
    assert outcome_of({"outcome": "win"}) == "win"
    assert outcome_of({"outcome": "loss"}) == "loss"
    assert outcome_of({"outcome": "unknown"}) == "unknown"
    assert outcome_of({"outcome": ""}) == "open"
    assert outcome_of({"outcome": "OPEN"}) == "open"


def test_summary_counts_and_totals():
    rows = [
        _row(asset="btc", setup="fade", direction="NO", outcome="tp", pnl_cents=15),
        _row(asset="btc", setup="fade", direction="NO", outcome="loss", pnl_cents=-13),
        _row(asset="eth", setup="dip", direction="YES", outcome="win", pnl_cents=90),
        _row(asset="eth", setup="dip", direction="YES", outcome=""),
    ]

    summary = summarize(rows)

    assert summary["alerts"] == 4
    assert summary["closed"] == 3
    assert summary["open"] == 1
    assert summary["counts"]["tp"] == 1
    assert summary["counts"]["win"] == 1
    assert summary["counts"]["loss"] == 1
    assert summary["pnl_cents"] == pytest.approx(92.0)
    assert summary["win_rate"] == pytest.approx(2 / 3)
    assert summary["by_setup"]["fade"]["pnl_cents"] == pytest.approx(2.0)
    assert summary["by_asset"]["eth"]["pnl_cents"] == pytest.approx(90.0)
    assert summary["by_direction"]["NO"]["closed"] == 2


def test_summary_of_an_empty_journal():
    summary = summarize([])

    assert summary["alerts"] == 0
    assert summary["pnl_cents"] == 0
    assert summary["win_rate"] is None


def test_report_lists_every_alert_and_the_totals():
    rows = [
        _row(alert_ts_iso="2026-12-12T13:00:00", asset="btc", setup="fade",
             ticker="KXBTC15M-1", direction="NO", entry_ask_cents=13,
             tp_target_cents=28, outcome="tp", pnl_cents=15),
        _row(alert_ts_iso="2026-12-12T13:10:00", asset="eth", setup="dip",
             ticker="KXETH15M-1", direction="YES", entry_ask_cents=10,
             tp_target_cents="", outcome="", pnl_cents=""),
    ]

    text = build_report(rows)

    assert "2026-12-12T13:00:00" in text
    assert "btc/fade" in text
    assert "KXBTC15M-1" in text
    assert "+15c" in text
    assert "open" in text
    assert "total P/L" in text
    assert "Caveats" in text


def test_report_limit_shows_only_the_last_rows():
    rows = [
        _row(alert_ts_iso=f"2026-12-12T13:0{i}:00", asset="btc", setup="fade",
             ticker=f"T{i}", outcome="tp", pnl_cents=10)
        for i in range(5)
    ]

    text = build_report(rows, limit=2)

    assert "T4" in text
    assert "T3" in text
    assert "T2" not in text


def test_report_of_an_empty_journal_says_so():
    assert "No alerts" in build_report([])


def test_json_output_carries_the_summary_and_the_alerts():
    rows = [
        _row(alert_ts_iso="2026-12-12T13:00:00", asset="btc", setup="fade",
             ticker="KXBTC15M-1", direction="NO", entry_ask_cents=13,
             outcome="tp", pnl_cents=15),
    ]

    payload = json.loads(build_json(rows))

    assert payload["summary"]["pnl_cents"] == pytest.approx(15.0)
    assert payload["alerts"][0]["ticker"] == "KXBTC15M-1"
    assert payload["alerts"][0]["outcome"] == "tp"


def test_the_report_reads_a_journal_the_bot_is_writing(tmp_path):
    """The bot keeps appending while the report reads - both must work."""
    path = tmp_path / "alerts.csv"
    logbook = Logbook(path)
    logbook.add_alert({
        "alert_ts": 1797000000.0,
        "asset": "btc",
        "setup": "fade",
        "ticker": "KXBTC15M-1",
        "direction": "NO",
        "entry_ask_cents": 13,
        "tp_cents": 15,
        "tp_target_cents": 28,
    })

    # The bot fills in the outcome a moment later.
    logbook.update_alert(
        {"ticker": "KXBTC15M-1", "alert_ts": 1797000000.0, "setup": "fade"},
        {"outcome": "tp", "pnl_cents": 15},
    )

    summary = summarize(read_rows(path))

    assert summary["alerts"] == 1
    assert summary["pnl_cents"] == pytest.approx(15.0)


def test_telegram_report_shows_the_summary_and_the_last_alerts():
    rows = [
        _row(alert_ts="1797000000", alert_ts_iso="2026-12-12T13:00:00", asset="btc",
             setup="fade", ticker="KXBTC15M-1", direction="NO", entry_ask_cents=13,
             outcome="tp", pnl_cents=15),
        _row(alert_ts="1797000100", alert_ts_iso="2026-12-12T13:10:00", asset="eth",
             setup="dip", ticker="KXETH15M-1", direction="YES", entry_ask_cents=10,
             outcome="loss", pnl_cents=-10),
    ]

    text = build_telegram_report(rows)

    assert "total P/L: <b>+5c</b>" in text
    assert "hit rate: 50.0%" in text
    assert "btc/fade" in text
    assert "eth/dip" in text
    assert "+15c" in text
    assert "-10c" in text


def test_telegram_report_of_an_empty_journal():
    assert "No alerts" in build_telegram_report([])


def test_telegram_report_sorts_the_rows_by_time():
    rows = [
        _row(alert_ts="1797000100", alert_ts_iso="2026-12-12T13:10:00", asset="eth",
             setup="dip", ticker="KXETH15M-1", direction="YES", outcome="loss", pnl_cents=-10),
        _row(alert_ts="1797000000", alert_ts_iso="2026-12-12T13:00:00", asset="btc",
             setup="fade", ticker="KXBTC15M-1", direction="NO", outcome="tp", pnl_cents=15),
    ]

    text = build_telegram_report(rows)

    assert text.index("btc/fade") < text.index("eth/dip")
