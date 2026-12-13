"""
Tests for the archive that every live start does.

The bot archives the rows of the previous run before it starts, so the P/L
report of the running bot shows the alerts of this run only.
"""

from __future__ import annotations

import csv

import pytest

from k15m.archive import archive_previous_run
from k15m.logbook import HEADERS, Logbook
from k15m.report import build_report, read_rows, summarize


def _journal(tmp_path, rows=()):
    logbook = Logbook(tmp_path / "alerts.csv")
    for row in rows:
        logbook.add_alert(row)
    return logbook


def _row(**over):
    row = {
        "alert_ts": 1_797_000_000.0,
        "asset": "btc",
        "setup": "fade",
        "ticker": "KXBTC15M-26DEC122230-30",
        "direction": "NO",
        "entry_ask_cents": 12,
        "tp_cents": 15,
        "tp_target_cents": 27,
    }
    row.update(over)
    return row


def _rows_of(path):
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


# ------------------------------------------------------------- the archive
def test_the_previous_run_is_archived_and_the_journal_starts_over(tmp_path):
    logbook = _journal(tmp_path, [
        _row(outcome="loss", pnl_cents="-12.0"),
        _row(ticker="KXETH15M-26DEC122230-30", outcome="tp", pnl_cents="15.0"),
    ])

    result = archive_previous_run(logbook.path, now=1_797_000_100.0)

    assert result["archived"] == 2
    assert result["skipped"] is False
    archive_path = result["archive"]
    assert archive_path.exists()
    assert archive_path.parent.name == "archive"
    assert archive_path.name.startswith("alerts-through-")

    # The archive has the same rows and the same 21 columns.
    archived = _rows_of(archive_path)
    assert len(archived) == 2
    assert list(archived[0].keys()) == HEADERS
    assert {row["ticker"] for row in archived} == {
        "KXBTC15M-26DEC122230-30", "KXETH15M-26DEC122230-30",
    }

    # The live journal starts over with an empty header.
    assert _rows_of(logbook.path) == []
    with open(logbook.path, newline="", encoding="utf-8") as fh:
        assert next(csv.reader(fh)) == HEADERS

    # And the meta sidecar explains the archive.
    meta = result["meta"].read_text(encoding="utf-8")
    assert "archived rows  : 2" in meta


def test_the_archive_can_be_read_by_the_report(tmp_path):
    logbook = _journal(tmp_path, [_row(outcome="loss", pnl_cents="-12.0")])

    result = archive_previous_run(logbook.path, now=1_797_000_100.0)

    summary = summarize(read_rows(result["archive"]))
    assert summary["alerts"] == 1
    assert summary["pnl_cents"] == pytest.approx(-12.0)
    assert "total P/L" in build_report(read_rows(result["archive"]))


def test_an_empty_journal_is_left_alone(tmp_path):
    logbook = _journal(tmp_path)

    result = archive_previous_run(logbook.path, now=1_797_000_100.0)

    assert result["skipped"] is True
    assert result["archive"] is None
    assert not (tmp_path / "archive").exists()


def test_a_missing_journal_is_not_an_error(tmp_path):
    result = archive_previous_run(tmp_path / "nothing.csv", now=1_797_000_100.0)

    assert result["skipped"] is True
    assert result["archived"] == 0


def test_the_open_alerts_move_into_the_archive_too(tmp_path):
    logbook = _journal(tmp_path, [_row(outcome="")])

    result = archive_previous_run(logbook.path, include_open=True, now=1_797_000_100.0)

    assert result["open"] == 1
    assert result["archived"] == 1
    assert _rows_of(logbook.path) == []


def test_the_open_alerts_can_stay_in_the_live_journal(tmp_path):
    logbook = _journal(tmp_path, [_row(outcome="")])

    result = archive_previous_run(logbook.path, include_open=False, now=1_797_000_100.0)

    assert result["open"] == 1
    assert result["archived"] == 0
    assert len(_rows_of(logbook.path)) == 1


def test_the_archive_name_is_unique_per_start(tmp_path):
    logbook = _journal(tmp_path, [_row(outcome="loss", pnl_cents="-12.0")])

    first = archive_previous_run(logbook.path, now=1_797_000_100.0)
    logbook.add_alert(_row(ticker="KXSOL15M-26DEC122230-30", outcome="loss", pnl_cents="-10.0"))
    second = archive_previous_run(logbook.path, now=1_797_000_101.0)

    assert first["archive"] != second["archive"]
    assert second["archived"] == 1


# ------------------------------------------------------------ the live start
def test_the_live_start_archives_the_previous_run(tmp_path, config):
    from k15m.main import _archive_previous_run

    logbook = _journal(tmp_path, [_row(outcome="loss", pnl_cents="-12.0")])

    _archive_previous_run(str(logbook.path), config)

    assert _rows_of(logbook.path) == []
    archives = list((tmp_path / "archive").glob("*.csv"))
    assert len(archives) == 1
    assert len(_rows_of(archives[0])) == 1


def test_the_live_start_can_leave_the_journal_alone(tmp_path, config):
    from k15m.main import _archive_previous_run

    logbook = _journal(tmp_path, [_row(outcome="loss", pnl_cents="-12.0")])
    config.raw.setdefault("logging", {})["archive_on_start"] = False

    _archive_previous_run(str(logbook.path), config)

    assert len(_rows_of(logbook.path)) == 1
    assert not (tmp_path / "archive").exists()


def test_a_failing_archive_does_not_stop_the_bot(tmp_path, config, monkeypatch):
    import k15m.archive as archive_module
    from k15m.main import _archive_previous_run

    def boom(*args, **kwargs):
        raise OSError("the journal is locked")

    monkeypatch.setattr(archive_module, "archive_previous_run", boom)
    logbook = _journal(tmp_path, [_row(outcome="loss", pnl_cents="-12.0")])

    _archive_previous_run(str(logbook.path), config)

    # The rows are still there - a failed archive never eats anything.
    assert len(_rows_of(logbook.path)) == 1
