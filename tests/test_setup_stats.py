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


def test_the_money_numbers_are_the_ones_of_the_rows():
    """
    The profit factor, the payoff and the ROI on the turnover.

    Two wins of +20c against two losses of -10c: the profit factor is 2,
    the payoff is 2, the capital is 60c (four contracts at 10c, 10c, 20c
    and 20c) and the P/L is +20c on it.
    """
    rows = [
        _row("T1", "momentum", "YES", 10, "win", 20, 1000.0),
        _row("T2", "momentum", "YES", 10, "win", 20, 1001.0),
        _row("T3", "momentum", "YES", 20, "loss", -10, 1002.0),
        _row("T4", "momentum", "YES", 20, "loss", -10, 1003.0),
    ]
    stats = group_stats(rows)
    assert stats["gross_profit_cents"] == 40
    assert stats["gross_loss_cents"] == 20
    assert abs(stats["profit_factor"] - 2.0) < 1e-9
    assert abs(stats["payoff_ratio"] - 2.0) < 1e-9
    assert stats["capital_cents"] == 60
    assert abs(stats["roi_on_turnover"] - (20 / 60)) < 1e-9


def test_the_win_rate_carries_an_interval():
    """
    A hit rate without an interval is not a measurement.

    60 of 86 hits is 69.8%, but the interval has to be wide: the sample
    cannot tell 59% from 79%.
    """
    rows = []
    for i in range(86):
        won = i < 60
        rows.append(
            _row(f"T{i}", "momentum", "YES", 20, "win" if won else "loss",
                 20 if won else -20, 1000.0 + i)
        )
    stats = group_stats(rows)
    assert abs(stats["win_rate"] - (60 / 86)) < 1e-9
    assert stats["win_rate_ci_low"] < 0.60
    assert stats["win_rate_ci_high"] > 0.78


def test_the_drawdown_and_the_losing_streak():
    """The worst dip of the cumulative P/L and the longest losing streak."""
    rows = [
        _row("T1", "dip", "YES", 10, "win", 30, 1000.0),
        _row("T2", "dip", "YES", 10, "loss", -10, 1001.0),
        _row("T3", "dip", "YES", 10, "loss", -10, 1002.0),
        _row("T4", "dip", "YES", 10, "win", 30, 1003.0),
    ]
    stats = group_stats(rows)
    # 30, 20, 10, 40 - the deepest dip below the peak is 20c.
    assert abs(stats["max_drawdown_cents"] - 20) < 1e-9
    assert stats["longest_loss_streak"] == 2


def test_the_run_without_the_alerts_that_expired_in_the_money():
    """
    A run can be carried by a few big wins.

    The rows that expired in the money pay the whole stake, so the sample
    without them says how much of the result depends on them.
    """
    rows = [
        _row("T1", "momentum", "YES", 20, "win", 80, 1000.0),
        _row("T2", "momentum", "YES", 20, "tp", 12, 1001.0),
        _row("T3", "momentum", "YES", 20, "loss", -20, 1002.0),
    ]
    stats = setup_stats(rows)
    overall = stats["overall"]
    assert overall["expiry_wins"] == 1
    assert overall["expiry_win_pnl_cents"] == 80
    without = stats["without_expiry_wins"]
    assert without["alerts"] == 2
    assert without["pnl_cents"] == -8


def test_the_groups_cover_the_direction_and_the_entry_price():
    """The side and the price paid are part of the measurement."""
    rows = [
        _row("T1", "dip", "YES", 5, "tp", 10, 1000.0),
        _row("T2", "dip", "NO", 35, "loss", -35, 1001.0),
    ]
    stats = setup_stats(rows)
    assert stats["by_direction"]["YES"]["alerts"] == 1
    assert stats["by_direction"]["NO"]["alerts"] == 1
    assert stats["by_entry_bucket"]["00-09c"]["alerts"] == 1
    assert stats["by_entry_bucket"]["30c+"]["alerts"] == 1


def test_the_settlement_source_is_part_of_the_measurement():
    """
    Where a verdict comes from decides how much it is worth.

    A win that the bot booked from its own reading at the close is not the
    same thing as one that Kalshi settled.
    """
    rows = [
        _row("T1", "dip", "YES", 10, "loss", -10, 1000.0),
        _row("T2", "dip", "YES", 10, "tp", 10, 1001.0),
    ]
    stats = setup_stats(rows)
    sources = stats["by_settlement_source"]
    assert sources["bot"]["rows"] == 1
    assert sources["bot"]["losses"] == 1
    assert sources["bot"]["pnl_cents"] == -10
    assert sources["tp_exit"]["rows"] == 0
    text = "\n".join(format_stats(stats))
    assert "by settlement source" in text


def test_an_empty_journal_does_not_break_the_numbers():
    """No rows: no divisions by zero, no crash."""
    stats = setup_stats([])
    assert stats["alerts"] == 0
    assert stats["overall"]["win_rate"] is None
    assert stats["overall"]["profit_factor"] is None
    assert stats["overall"]["roi_on_turnover"] is None
    assert stats["overall"]["max_drawdown_cents"] == 0
    text = "\n".join(format_stats(stats))
    assert "no alerts" in text
