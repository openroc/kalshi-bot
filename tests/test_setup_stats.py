"""
The measurement layer (Layer 3).

The point of the module is not the numbers - it is the sample gate.  A setup
whose numbers are based on a handful of alerts over one afternoon are noise,
and the tool has to say so instead of letting the numbers be used to move a
threshold.

These tests pin down:

  * the duplicate alerts of two bots are counted once,
  * the reference journal wins when the same alert is in two files,
  * the breakeven win rate is the one of the actual win/loss sizes,
  * the sample gate needs closed alerts *and* trading days,
  * the open alerts are not counted as closed ones.
"""

from __future__ import annotations

from k15m.setup_stats import dedupe, format_stats, group_stats, setup_stats


def _row(ticker, setup, direction, entry, outcome, pnl, ts, asset="gold"):
    return {
        "ticker": ticker,
        "setup": setup,
        "direction": direction,
        "asset": asset,
        "entry_ask_cents": str(entry),
        "outcome": outcome,
        "pnl_cents": "" if pnl is None else str(pnl),
        "alert_ts": str(ts),
        "_journal": "alerts.csv",
    }


def test_the_same_alert_of_two_bots_is_counted_once():
    """Two machines see the same signal - that is one alert, not two."""
    rows = [
        _row("KXTEST15M-26DEC091200-15", "dip", "YES", 10, "loss", -10, 1000.0),
        _row("KXTEST15M-26DEC091200-15", "dip", "YES", 10, "loss", -10, 1005.0),
    ]
    kept, dropped = dedupe(rows)
    assert len(kept) == 1
    assert dropped == 1


def test_different_setups_of_one_contract_stay_separate():
    """The identity is (ticker, setup, direction, entry price)."""
    rows = [
        _row("KXTEST15M-26DEC091200-15", "dip", "YES", 10, "loss", -10, 1000.0),
        _row("KXTEST15M-26DEC091200-15", "momentum", "YES", 19, "loss", -19, 1100.0),
    ]
    kept, dropped = dedupe(rows)
    assert len(kept) == 2
    assert dropped == 0


def test_the_same_setup_at_a_different_price_is_the_same_alert():
    """
    Two bots see the same signal a second apart - at slightly different prices.

    That is one alert, not two, so the entry price is not part of the key.
    """
    rows = [
        _row("KXTEST15M-26DEC091200-15", "dip", "YES", 10, "loss", -10, 1000.0),
        _row("KXTEST15M-26DEC091200-15", "dip", "YES", 13, "loss", -13, 1010.0),
    ]
    kept, dropped = dedupe(rows)
    assert len(kept) == 1
    assert dropped == 1


def test_the_sides_of_one_contract_stay_separate():
    """Buy NO and buy YES on one contract are two different alerts."""
    rows = [
        _row("KXTEST15M-26DEC091200-15", "fade", "NO", 13, "loss", -13, 1000.0),
        _row("KXTEST15M-26DEC091200-15", "fade", "YES", 12, "loss", -12, 1010.0),
    ]
    kept, dropped = dedupe(rows)
    assert len(kept) == 2
    assert dropped == 0


def test_the_reference_journal_wins_a_duplicate():
    """The row of the reference journal is the one that is kept."""
    rows = [
        dict(_row("KXTEST15M-26DEC091200-15", "dip", "YES", 10, "loss", -10, 1000.0),
             _journal="windows.csv"),
        dict(_row("KXTEST15M-26DEC091200-15", "dip", "YES", 10, "loss", -10, 1000.0),
             _journal="mac.csv"),
    ]
    kept, _dropped = dedupe(rows, reference="mac.csv")
    assert len(kept) == 1
    assert kept[0]["_journal"] == "mac.csv"


def test_a_closed_row_wins_over_an_open_one():
    """The row that carries the result is the useful one."""
    rows = [
        _row("KXTEST15M-26DEC091200-15", "dip", "YES", 10, "", None, 1000.0),
        _row("KXTEST15M-26DEC091200-15", "dip", "YES", 10, "loss", -10, 1000.0),
    ]
    kept, _dropped = dedupe(rows)
    assert len(kept) == 1
    assert kept[0]["outcome"] == "loss"


def test_the_breakeven_win_rate_uses_the_real_sizes():
    """
    The breakeven win rate is not 50%.

    A setup that wins 20c and loses 10c needs a 1/3 win rate to break even.
    """
    rows = [
        _row("T1", "momentum", "YES", 20, "win", 20, 1000.0),
        _row("T2", "momentum", "YES", 20, "win", 20, 1001.0),
        _row("T3", "momentum", "YES", 10, "loss", -10, 1002.0),
    ]
    stats = group_stats(rows)
    assert stats["closed"] == 3
    assert stats["win_rate"] == 2 / 3
    assert abs(stats["avg_win_cents"] - 20) < 1e-9
    assert abs(stats["avg_loss_cents"] - 10) < 1e-9
    assert abs(stats["breakeven_win_rate"] - (10 / 30)) < 1e-9
    assert abs(stats["ev_cents"] - (30 / 3)) < 1e-9


def test_open_alerts_are_not_closed_alerts():
    """An alert without an outcome is still open."""
    rows = [
        _row("T1", "dip", "YES", 10, "", None, 1000.0),
        _row("T2", "dip", "YES", 10, "loss", -10, 1001.0),
    ]
    stats = group_stats(rows)
    assert stats["alerts"] == 2
    assert stats["closed"] == 1
    assert stats["open"] == 1


def test_the_sample_gate_needs_alerts_and_days():
    """30 closed alerts over 3 trading days - both of them."""
    base = 1797000000.0        # midnight UTC
    rows = []
    for day in range(3):
        for i in range(10):
            rows.append(
                _row(f"T{day}-{i}", "momentum", "YES", 20, "win", 20,
                     base + day * 86400.0 + i * 60.0)
            )
    stats = setup_stats(rows)
    momentum = stats["by_setup"]["momentum"]
    assert momentum["closed"] == 30
    assert momentum["day_count"] == 3
    assert momentum["sufficient"] is True

    # The same 30 alerts, but on a single day: not enough.
    one_day = [
        _row(f"S{i}", "momentum", "YES", 20, "win", 20, base + i * 60.0)
        for i in range(30)
    ]
    stats = setup_stats(one_day)
    assert stats["by_setup"]["momentum"]["closed"] == 30
    assert stats["by_setup"]["momentum"]["day_count"] == 1
    assert stats["by_setup"]["momentum"]["sufficient"] is False


def test_a_small_sample_is_marked_as_too_small():
    """The verdict is the point of the module."""
    rows = [_row("T1", "fade", "NO", 13, "loss", -13, 1000.0)]
    stats = setup_stats(rows)
    assert stats["by_setup"]["fade"]["sufficient"] is False
    text = "\n".join(format_stats(stats))
    assert "too small - do not tune" in text
