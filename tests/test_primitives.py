"""
The shared primitives and the semantics of the wrappers around them.

The helpers in ``k15m.primitives`` replaced copy-pasted code in five
modules.  Two of them were never quite the same, and the difference matters:

  * ``report.read_rows`` treats an unreadable journal as "nothing to show"
    and returns an empty list,
  * ``archive.read_rows`` lets the ``OSError`` through - the archive is
    written before a run and a failure there must be visible.

Both are kept: the wrapper decides, the primitive only reads.  The same
holds for the two timestamp dialects - the journal writes naive local
stamps, the Kalshi API writes UTC stamps with a "Z".
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from k15m import archive, primitives, report


# ---------------------------------------------------------------- timestamps
def test_parse_ts_reads_epoch_and_naive_iso():
    assert primitives.parse_ts("1797067800") == pytest.approx(1797067800.0)
    assert primitives.parse_ts(1797067800) == pytest.approx(1797067800.0)
    naive = datetime(2026, 12, 12, 17, 50).timestamp()
    assert primitives.parse_ts("2026-12-12T17:50") == pytest.approx(naive)
    assert primitives.parse_ts("2026-12-12 17:50:00") == pytest.approx(naive)


def test_parse_ts_never_raises():
    assert primitives.parse_ts(None) is None
    assert primitives.parse_ts("") is None
    assert primitives.parse_ts("   ") is None
    assert primitives.parse_ts("not a stamp") is None


def test_parse_api_ts_reads_utc():
    stamp = primitives.parse_api_ts("2026-12-17T05:30:00Z")
    expected = datetime(2026, 12, 17, 5, 30, tzinfo=timezone.utc).timestamp()
    assert stamp == pytest.approx(expected)


def test_parse_api_ts_reads_a_naive_stamp_as_utc():
    naive = primitives.parse_api_ts("2026-12-17T05:30:00")
    expected = datetime(2026, 12, 17, 5, 30, tzinfo=timezone.utc).timestamp()
    assert naive == pytest.approx(expected)


def test_the_two_dialects_do_not_mix():
    """A "Z" stamp and a naive stamp are different points in time."""
    z_stamp = primitives.parse_api_ts("2026-12-17T05:30:00Z")
    naive_stamp = primitives.parse_ts("2026-12-17T05:30:00")
    assert z_stamp != pytest.approx(naive_stamp)


def test_row_ts_falls_back_to_the_iso_column():
    assert primitives.row_ts({"alert_ts": "1797067800"}) == pytest.approx(1797067800.0)
    assert primitives.row_ts({"alert_ts_iso": "1797067800"}) == pytest.approx(1797067800.0)
    assert primitives.row_ts({}) is None


def test_to_float_ignores_bools_and_junk():
    assert primitives.to_float("12.5") == pytest.approx(12.5)
    assert primitives.to_float(7) == pytest.approx(7.0)
    assert primitives.to_float(True) is None
    assert primitives.to_float("abc") is None
    assert primitives.to_float(None) is None


# ----------------------------------------------------------------------- http
def test_parse_retry_after_reads_seconds_and_dates():
    assert primitives.parse_retry_after("5") == pytest.approx(5.0)
    assert primitives.parse_retry_after("") is None
    assert primitives.parse_retry_after(None) is None
    assert primitives.parse_retry_after("soon") is None


def test_parse_retry_after_reads_an_http_date():
    stamp = primitives.parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT")
    assert stamp is not None
    assert stamp <= 0.0  # a date in the past means "retry now"


# -------------------------------------------------------------------- journal
def _write_journal(path) -> None:
    path.write_text(
        "alert_ts,asset,setup,direction\n"
        "1797067800,gold,dip,YES\n"
        "1797067900,gold,momentum,NO\n"
        "1797068000,silver,dip,YES\n",
        encoding="utf-8",
    )


def test_read_journal_rows_reads_the_rows(tmp_path):
    path = tmp_path / "alerts.csv"
    _write_journal(path)
    rows = primitives.read_journal_rows(path)
    assert len(rows) == 3
    assert rows[0]["asset"] == "gold"


def test_read_journal_rows_missing_file_is_empty_by_default(tmp_path):
    missing = tmp_path / "nope.csv"
    assert primitives.read_journal_rows(missing) == []
    with pytest.raises(FileNotFoundError):
        primitives.read_journal_rows(missing, missing_ok=False)


def test_read_journal_rows_unreadable_file(tmp_path):
    # A directory cannot be read as a file - the OSError is the point.
    folder = tmp_path / "a-folder"
    folder.mkdir()
    assert primitives.read_journal_rows(folder) == []
    with pytest.raises(OSError):
        primitives.read_journal_rows(folder, ignore_errors=False)


def test_filter_setup_rows(tmp_path):
    path = tmp_path / "alerts.csv"
    _write_journal(path)
    rows = primitives.read_journal_rows(path)
    dip = primitives.filter_setup_rows(rows, "dip")
    assert [row["asset"] for row in dip] == ["gold", "silver"]
    yes = primitives.filter_setup_rows(rows, "dip", direction="YES")
    assert len(yes) == 2
    assert primitives.filter_setup_rows(rows, "fade") == []


# ------------------------------------------------------- the wrappers
def test_report_read_rows_ignores_an_unreadable_journal(tmp_path):
    folder = tmp_path / "a-folder"
    folder.mkdir()
    assert report.read_rows(folder) == []


def test_archive_read_rows_lets_the_error_through(tmp_path):
    folder = tmp_path / "a-folder"
    folder.mkdir()
    with pytest.raises(OSError):
        archive.read_rows(folder)


def test_both_wrappers_ignore_a_missing_journal(tmp_path):
    missing = tmp_path / "nope.csv"
    assert report.read_rows(missing) == []
    assert archive.read_rows(missing) == []
