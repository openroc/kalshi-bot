"""
Tests for the journal archiver (k15m/archive.py) and the era-aware report.

The archiver splits the journal when the rules of the bot change: the old
alerts move into an archive file, the live journal keeps the new era.
"""

from __future__ import annotations

import csv
from pathlib import Path

from k15m import archive
from k15m.logbook import HEADERS
from k15m.report import filter_rows, read_journals, summarize


def _row(ts: float, ticker: str, setup: str = "fade", outcome: str = "loss", pnl: str = "-10") -> dict:
    return {
        "alert_ts": str(ts),
        "alert_ts_iso": "2026-12-12T10:00:00",
        "asset": "btc",
        "setup": setup,
        "ticker": ticker,
        "target_price": "1",
        "direction": "YES",
        "entry_ask_cents": "10",
        "max_entry_cents": "12",
        "tp_cents": "15",
        "tp_target_cents": "25",
        "price_at_alert": "1",
        "minutes_left": "5",
        "filters": "",
        "odds_at_alert": "10",
        "odds_at_tp": "",
        "odds_at_expiry": "",
        "settlement_price": "1",
        "outcome": outcome,
        "pnl_cents": pnl,
        "notes": "",
    }


def _write_journal(path: Path, rows: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=HEADERS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def test_parse_ts_accepts_iso_and_epoch():
    assert archive.parse_ts("2026-12-12T17:50") is not None
    assert archive.parse_ts("1797067800") == 1797067800.0
    assert archive.parse_ts("not a date") is None
    assert archive.parse_ts("") is None


def test_split_rows_splits_on_the_cut_off():
    rows = [_row(100.0, "A"), _row(200.0, "B")]
    old, kept = archive.split_rows(rows, 150.0)
    assert [r["ticker"] for r in old] == ["A"]
    assert [r["ticker"] for r in kept] == ["B"]


def test_open_rows_stay_live_by_default():
    rows = [_row(100.0, "A", outcome="", pnl=""), _row(100.0, "B", outcome="loss")]
    old, kept = archive.split_rows(rows, 500.0)
    assert [r["ticker"] for r in kept] == ["A"]
    assert [r["ticker"] for r in old] == ["B"]


def test_open_rows_can_be_archived_on_purpose():
    rows = [_row(100.0, "A", outcome="", pnl="")]
    old, kept = archive.split_rows(rows, 500.0, keep_open=True)
    assert [r["ticker"] for r in old] == ["A"]
    assert kept == []


def test_archive_journal_moves_the_old_rows(tmp_path):
    journal = tmp_path / "alerts.csv"
    _write_journal(journal, [_row(100.0, "OLD"), _row(200.0, "NEW")])

    result = archive.archive_journal(journal, 150.0)

    archive_path = Path(result["archive"])
    assert archive_path.exists()
    assert result["archived"] == 1
    assert result["kept"] == 1

    # the archive keeps the journal format
    with archive_path.open("r", newline="", encoding="utf-8") as fh:
        archived = list(csv.DictReader(fh))
    assert len(archived) == 1
    assert archived[0]["ticker"] == "OLD"

    # the live journal keeps the new era
    with journal.open("r", newline="", encoding="utf-8") as fh:
        live = list(csv.DictReader(fh))
    assert [r["ticker"] for r in live] == ["NEW"]

    # and it explains itself
    meta = Path(result["meta"]).read_text(encoding="utf-8")
    assert "archived rows  : 1" in meta


def test_archive_journal_refuses_to_overwrite_an_archive(tmp_path):
    journal = tmp_path / "alerts.csv"
    _write_journal(journal, [_row(100.0, "OLD")])
    first = archive.archive_journal(journal, 500.0)

    # a new alert of the old era shows up and must not overwrite the archive
    _write_journal(journal, [_row(100.0, "OLD2")])
    try:
        archive.archive_journal(journal, 500.0)
    except FileExistsError:
        assert Path(first["archive"]).exists()
        return
    raise AssertionError("the second archive must not overwrite the first")


def test_archive_journal_dry_run_changes_nothing(tmp_path):
    journal = tmp_path / "alerts.csv"
    _write_journal(journal, [_row(100.0, "OLD")])
    result = archive.archive_journal(journal, 500.0, dry_run=True)
    assert result["archived"] == 1
    assert not Path(result["archive"]).exists()
    with journal.open("r", newline="", encoding="utf-8") as fh:
        assert len(list(csv.DictReader(fh))) == 1


def test_archive_journal_without_old_rows_does_nothing(tmp_path):
    journal = tmp_path / "alerts.csv"
    _write_journal(journal, [_row(1000.0, "NEW")])
    result = archive.archive_journal(journal, 500.0)
    assert result["skipped"] is True
    assert not (tmp_path / "archive").exists()


def test_report_merges_two_journals_and_labels_the_source(tmp_path):
    old = tmp_path / "alerts-legacy.csv"
    live = tmp_path / "alerts.csv"
    _write_journal(old, [_row(100.0, "OLD", outcome="loss", pnl="-10")])
    _write_journal(live, [_row(200.0, "NEW", outcome="tp", pnl="15")])

    rows = read_journals([old, live])
    assert [r["ticker"] for r in rows] == ["OLD", "NEW"]
    assert rows[0]["_journal"] == "alerts-legacy.csv"
    assert rows[1]["_journal"] == "alerts.csv"

    summary = summarize(rows)
    assert summary["alerts"] == 2
    assert summary["pnl_cents"] == 5
    assert summary["by_journal"]["alerts-legacy.csv"]["pnl_cents"] == -10
    assert summary["by_journal"]["alerts.csv"]["pnl_cents"] == 15


def test_report_filters_by_time_window():
    rows = [_row(100.0, "OLD"), _row(200.0, "NEW")]
    kept = filter_rows(rows, since=150.0)
    assert [r["ticker"] for r in kept] == ["NEW"]
    kept = filter_rows(rows, until=150.0)
    assert [r["ticker"] for r in kept] == ["OLD"]
    kept = filter_rows(rows, since=50.0, until=150.0)
    assert [r["ticker"] for r in kept] == ["OLD"]
    # an ISO cut-off works as well
    kept = filter_rows(rows, since="1970-01-01T00:00:01")
    assert [r["ticker"] for r in kept] == ["OLD", "NEW"]


def test_logbook_survives_a_rotated_journal(tmp_path):
    """A journal that was archived under the bot must not corrupt other rows."""
    from k15m.logbook import Logbook

    journal = tmp_path / "alerts.csv"
    _write_journal(journal, [_row(100.0, "OLD1"), _row(101.0, "OLD2")])

    book = Logbook(journal)
    old_key = {"ticker": "OLD1", "alert_ts": "100.0", "setup": "fade"}

    # the journal is rotated: the old rows move into an archive
    archive.archive_journal(journal, 500.0)
    with journal.open("w", newline="", encoding="utf-8") as fh:
        csv.DictWriter(fh, fieldnames=HEADERS).writeheader()

    # a stale index must not write into another alert's row
    book.update_alert(old_key, {"outcome": "tp", "pnl_cents": "999"})
    with journal.open("r", newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows == []
