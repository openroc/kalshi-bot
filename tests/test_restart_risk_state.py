"""
A restart must not reset the limits of the day.

The live start archives the rows of the previous run before the engine is
built (see ``k15m.main._archive_previous_run``).  The archived rows are gone
from the journal, so the risk layer has to be seeded from the archive - a
daily loss limit that a restart resets is not a limit.

The rows that were still open when the bot stopped are the exception: the
archive took them away from the bot, so they are never settled.  Their stake
must not be booked as an open position, otherwise a position nobody holds
blocks the next alert.
"""

from __future__ import annotations

import csv

from k15m.engine import Engine
from k15m.logbook import Logbook
from k15m.main import _archive_previous_run
from k15m.settings_store import SettingsStore

# A fixed moment, so "today" is the same for the test and the code.
# 1_797_000_000 is 2026-12-11 22:40 local time.
NOW = 1_797_000_000.0
DAY = 1_796_996_400.0      # 21:40 - the same calendar day
SAME_WINDOW = 1_796_999_940.0  # 22:39 - the same 15-minute window as NOW


def _row(**over):
    row = {
        "alert_ts": DAY,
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


def _journal(tmp_path, rows):
    logbook = Logbook(tmp_path / "alerts.csv")
    for row in rows:
        logbook.add_alert(row)
    return logbook


def _engine(tmp_path, config, archived_rows):
    return Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=None,
        logbook=Logbook(tmp_path / "alerts.csv"),
        clock=lambda: NOW,
        archived_rows=archived_rows,
    )


def _risk_config(config, **over):
    risk = dict(config.raw.get("risk", {}) or {})
    risk.update(over)
    config.raw["risk"] = risk
    return config


def test_the_daily_loss_limit_survives_the_restart(tmp_path, config):
    """The archived loss of the day still blocks the next alert."""
    logbook = _journal(tmp_path, [_row(outcome="loss", pnl_cents="-160.0")])
    _risk_config(
        config,
        max_trade_cents=40,
        max_open_exposure_cents=40,
        max_total_exposure_cents=100,
        max_daily_loss_cents=150,
        max_daily_alerts=100,
    )

    archived_rows = _archive_previous_run(str(logbook.path), config)
    assert len(archived_rows) == 1

    engine = _engine(tmp_path, config, archived_rows)

    assert engine._risk.daily_pnl(NOW) == -160
    decision = engine._risk.decide("btc", 12, NOW, open_exposure=0, total_exposure=0)
    assert decision.allowed is False
    assert decision.limit == "max_daily_loss_cents"


def test_the_daily_alert_count_survives_the_restart(tmp_path, config):
    logbook = _journal(tmp_path, [
        _row(outcome="loss", pnl_cents="-10.0"),
        _row(ticker="KXETH15M-26DEC122230-30", outcome="tp", pnl_cents="15.0"),
    ])
    _risk_config(config, max_daily_alerts=2, max_daily_loss_cents=150)

    archived_rows = _archive_previous_run(str(logbook.path), config)
    engine = _engine(tmp_path, config, archived_rows)

    assert engine._risk.daily_alerts(NOW) == 2
    decision = engine._risk.decide("btc", 12, NOW, open_exposure=0, total_exposure=0)
    assert decision.allowed is False
    assert decision.limit == "max_daily_alerts"


def test_the_archived_open_alerts_do_not_open_a_phantom_position(tmp_path, config):
    """An alert the bot will never settle must not block the next one."""
    logbook = _journal(tmp_path, [_row(outcome="")])
    _risk_config(config, max_open_exposure_cents=40, max_total_exposure_cents=100)

    archived_rows = _archive_previous_run(str(logbook.path), config)
    engine = _engine(tmp_path, config, archived_rows)

    # The alert counts as an alert of the day ...
    assert engine._risk.daily_alerts(NOW) == 1
    # ... but it is not an open position any more.
    assert engine._risk.open_exposure("btc") == 0
    assert engine._risk.total_exposure() == 0
    decision = engine._risk.decide("btc", 12, NOW)
    assert decision.allowed is True


def test_the_window_counter_counts_the_archived_alerts(tmp_path, config):
    """The burst guard of the window is not reset by a restart either."""
    logbook = _journal(tmp_path, [
        _row(ticker="KXBTC15M-26DEC122230-30", alert_ts=SAME_WINDOW),
        _row(ticker="KXETH15M-26DEC122230-30", alert_ts=SAME_WINDOW),
    ])
    config.raw.setdefault("risk", {})["max_alerts_per_window"] = 2

    archived_rows = _archive_previous_run(str(logbook.path), config)
    engine = _engine(tmp_path, config, archived_rows)

    # Both alerts are in the window that is running right now.
    assert engine._window_alerts.get(engine._window_bucket(NOW)) == 2


def test_the_journal_rows_are_still_seeded_as_before(tmp_path, config):
    """The live journal keeps its own seeding - open rows are positions."""
    logbook = _journal(tmp_path, [_row(outcome="")])
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=None,
        logbook=logbook,
        clock=lambda: NOW,
    )

    assert engine._risk.daily_alerts(NOW) == 1
    assert engine._risk.open_exposure("btc") == 12


def test_the_journal_of_the_restart_is_the_empty_one(tmp_path, config):
    """The archive still empties the journal - the rows are not lost."""
    logbook = _journal(tmp_path, [_row(outcome="loss", pnl_cents="-12.0")])

    archived_rows = _archive_previous_run(str(logbook.path), config)

    with open(logbook.path, newline="", encoding="utf-8-sig") as fh:
        assert list(csv.DictReader(fh)) == []
    assert len(archived_rows) == 1
    assert archived_rows[0]["ticker"] == "KXBTC15M-26DEC122230-30"
