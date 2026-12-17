"""The risk limits (P0-4).

Every limit is off until it is given a number: a missing key and a zero mean
the same thing.  The tests below pin that down, the order of the checks and
the fact that a restart cannot reset a limit.
"""

from __future__ import annotations

import time

from k15m import risk
from k15m.risk import RiskBook, RiskLimits, replay


# ------------------------------------------------------------- the limits
def test_a_missing_limit_is_off():
    limits = RiskLimits.from_config({})
    assert limits.max_trade_cents is None
    assert limits.max_open_exposure_cents is None
    assert limits.max_total_exposure_cents is None
    assert limits.max_daily_loss_cents is None
    assert limits.max_daily_alerts is None
    assert limits.enabled is False


def test_a_zero_limit_is_off():
    limits = RiskLimits.from_config({
        "max_trade_cents": 0,
        "max_open_exposure_cents": 0,
        "max_daily_loss_cents": 0,
        "max_daily_alerts": 0,
    })
    assert limits.enabled is False


def test_a_limit_with_a_number_is_on():
    limits = RiskLimits.from_config({"max_trade_cents": 15})
    assert limits.max_trade_cents == 15
    assert limits.enabled is True


def test_a_broken_limit_is_off_and_not_an_error():
    limits = RiskLimits.from_config({"max_trade_cents": "not a number"})
    assert limits.max_trade_cents is None


def test_the_limits_describe_themselves():
    lines = RiskLimits.from_config({"max_trade_cents": 15}).describe()
    assert any("max_trade_cents" in line and "15c" in line for line in lines)
    assert any("max_daily_loss_cents" in line and "off" in line for line in lines)


# ----------------------------------------------------------- the decision
def test_without_a_limit_everything_is_allowed():
    book = RiskBook(RiskLimits.from_config({}))
    assert book.decide("gold", 100).allowed is True


def test_a_trade_that_is_too_big_is_refused():
    book = RiskBook(RiskLimits.from_config({"max_trade_cents": 15}))
    decision = book.decide("gold", 20)
    assert decision.allowed is False
    assert decision.limit == "max_trade_cents"


def test_the_daily_loss_circuit_breaker_comes_first():
    book = RiskBook(RiskLimits.from_config({
        "max_daily_loss_cents": 50,
        "max_trade_cents": 1000,
    }))
    book.note_pnl(-50)
    decision = book.decide("gold", 10)
    assert decision.allowed is False
    assert decision.limit == "max_daily_loss_cents"


def test_the_daily_loss_limit_needs_the_loss_to_be_reached():
    book = RiskBook(RiskLimits.from_config({"max_daily_loss_cents": 50}))
    book.note_pnl(-49)
    assert book.decide("gold", 10).allowed is True


def test_the_daily_alert_limit_counts_the_alerts_of_the_day():
    book = RiskBook(RiskLimits.from_config({"max_daily_alerts": 2}))
    book.note_alert()
    book.note_alert()
    decision = book.decide("gold", 10)
    assert decision.allowed is False
    assert decision.limit == "max_daily_alerts"


def test_the_first_alert_of_an_asset_is_never_blocked_by_its_own_size():
    # The same rule the engine has used all along: the cap limits the
    # *additional* alerts, a single position is never refused.
    book = RiskBook(RiskLimits.from_config({"max_open_exposure_cents": 5}))
    assert book.decide("gold", 20).allowed is True


def test_the_second_alert_of_an_asset_is_capped():
    book = RiskBook(RiskLimits.from_config({"max_open_exposure_cents": 15}))
    book.note_open("gold", 10)
    decision = book.decide("gold", 10)
    assert decision.allowed is False
    assert decision.limit == "max_open_exposure_cents"


def test_the_exposure_of_one_asset_does_not_block_another():
    book = RiskBook(RiskLimits.from_config({"max_open_exposure_cents": 15}))
    book.note_open("gold", 10)
    assert book.decide("silver", 10).allowed is True


def test_the_total_exposure_is_absolute():
    book = RiskBook(RiskLimits.from_config({"max_total_exposure_cents": 15}))
    book.note_open("gold", 10)
    decision = book.decide("silver", 10)
    assert decision.allowed is False
    assert decision.limit == "max_total_exposure_cents"


def test_the_caller_can_hand_in_the_exposure():
    """
    The engine owns the open positions and hands the numbers in, so there is
    one exposure in the system and not two books that drift apart.
    """
    book = RiskBook(RiskLimits.from_config({"max_open_exposure_cents": 15}))
    assert book.decide("gold", 10, open_exposure=10).allowed is False
    assert book.decide("gold", 10, open_exposure=0).allowed is True


# --------------------------------------------------------------- the seeding
#: A timestamp of another day, used by the tests that need a row that does
#: not belong to today.
OTHER_DAY = "1700000000"


def _row(**fields):
    # The default is "now", so that a limit that is checked against today is
    # checked against the row.  The tests that need a row of another day say
    # so explicitly.
    row = {
        "alert_ts": str(time.time()),
        "asset": "gold",
        "setup": "dip",
        "ticker": "KXGOLD15M-26DEC161200-15",
        "entry_ask_cents": "12",
        "outcome": "",
        "pnl_cents": "",
    }
    row.update(fields)
    return row


def test_the_seeding_books_the_pnl_and_the_alerts():
    book = RiskBook(RiskLimits())
    book.seed_from_rows([
        _row(alert_ts=OTHER_DAY, outcome="loss", pnl_cents="-60"),
        _row(alert_ts=OTHER_DAY, outcome="tp", pnl_cents="12"),
    ])
    # The P/L is booked on the day the alert fired, not on the day of the
    # restart.
    assert book.daily_pnl(1700000000) == -48
    assert book.daily_alerts(1700000000) == 2


def test_the_seeding_keeps_the_open_positions_open():
    book = RiskBook(RiskLimits())
    book.seed_from_rows([_row()])
    assert book.open_exposure("gold") == 12
    assert book.total_exposure() == 12


def test_a_restart_does_not_reset_the_daily_loss_limit():
    """
    A daily loss limit that can be reset by restarting the bot is not a
    limit - so the P/L of the day is read back from the journal.
    """
    limits = RiskLimits.from_config({"max_daily_loss_cents": 50})
    book = RiskBook(limits)
    book.seed_from_rows([_row(outcome="loss", pnl_cents="-60")])
    assert book.decide("gold", 10).allowed is False


def test_a_restart_does_not_reset_the_daily_alert_limit():
    limits = RiskLimits.from_config({"max_daily_alerts": 2})
    book = RiskBook(limits)
    book.seed_from_rows([_row(), _row()])
    assert book.decide("gold", 10).allowed is False


def test_the_seeding_does_not_touch_the_pnl_of_another_day():
    book = RiskBook(RiskLimits())
    book.seed_from_rows([_row(alert_ts=OTHER_DAY, outcome="loss", pnl_cents="-60")])
    assert book.daily_pnl() == 0


# ---------------------------------------------------------------- the replay
def test_the_replay_counts_what_a_limit_would_have_blocked():
    rows = [
        _row(alert_ts="1700000000", entry_ask_cents="20", outcome="loss", pnl_cents="-20"),
        _row(alert_ts="1700000100", entry_ask_cents="20", outcome="loss", pnl_cents="-20"),
    ]
    result = replay(rows, RiskLimits.from_config({"max_trade_cents": 15}))
    assert result["alerts"] == 2
    assert result["allowed"] == 0
    assert result["blocked"] == 2
    assert result["blocked_by_limit"] == {"max_trade_cents": 2}


def test_the_replay_without_a_limit_lets_everything_through():
    rows = [_row(alert_ts="1700000000", outcome="loss", pnl_cents="-12")]
    result = replay(rows, RiskLimits())
    assert result["allowed"] == 1
    assert result["blocked"] == 0


def test_the_replay_reports_the_limits_it_used():
    result = replay([_row()], RiskLimits.from_config({"max_trade_cents": 15}))
    assert result["enabled"] is True
    lines = risk.format_replay(result)
    assert any("max_trade_cents" in line for line in lines)


# --------------------------------------------------------------------- the cli
def test_the_cli_replays_a_journal(tmp_path, capsys):
    journal = tmp_path / "alerts.csv"
    journal.write_text(
        "alert_ts,asset,setup,ticker,entry_ask_cents,outcome,pnl_cents\n"
        "1700000000,gold,dip,KXGOLD15M-26DEC161200-15,20,loss,-20\n",
        encoding="utf-8",
    )
    config = tmp_path / "config.yaml"
    config.write_text("risk:\n  max_trade_cents: 15\n", encoding="utf-8")
    code = risk.main(["--logbook", str(journal), "--config", str(config)])
    assert code == 0
    out = capsys.readouterr().out
    assert "blocked by a limit" in out
    assert "max_trade_cents" in out


# ------------------------------------------------------- the day of the P/L

def _local_ts(text: str) -> float:
    """A local time as a timestamp (``2026-12-16 23:59:00``)."""
    return time.mktime(time.strptime(text, "%Y-%m-%d %H:%M:%S"))


def test_the_pnl_of_an_alert_before_midnight_stays_on_that_day():
    """
    An alert of 23:59 that closes after midnight belongs to the day it was
    fired - the same day the bot books it on.  A replay that booked the P/L
    at the close would move it into the next day and would not agree with the
    bot it replays.
    """
    ts = _local_ts("2026-12-16 23:59:00")
    rows = [
        _row(alert_ts=str(ts), minutes_left="10", outcome="loss", pnl_cents="-40"),
    ]
    result = replay(rows, RiskLimits())
    assert result["daily_pnl_cents"] == {"2026-12-16": -40}


def test_the_daily_loss_limit_does_not_carry_a_loss_over_midnight():
    """
    The loss of an alert of 23:59 is the loss of *that* day.  It must not
    stop the first alert of the next day: the bot never lost money on that
    day, and a limit that trips on the loss of yesterday is not a limit of
    today.
    """
    late = _local_ts("2026-12-16 23:59:00")
    early = _local_ts("2026-12-17 00:10:00")
    rows = [
        _row(alert_ts=str(late), minutes_left="6", outcome="loss", pnl_cents="-40"),
        _row(alert_ts=str(early), minutes_left="1", outcome="loss", pnl_cents="-10"),
    ]
    limits = RiskLimits.from_config({"max_daily_loss_cents": 30})
    result = replay(rows, limits)
    assert result["blocked"] == 0
    # The loss of the late alert is on the day of the late alert.
    assert result["daily_pnl_cents"]["2026-12-16"] == -40


def test_a_loss_of_the_same_day_does_stop_the_next_alert():
    """The counterpart: a loss of the day itself does trip the limit."""
    ts = _local_ts("2026-12-16 12:00:00")
    rows = [
        _row(alert_ts=str(ts), minutes_left="1", outcome="loss", pnl_cents="-40"),
        _row(alert_ts=str(ts + 120), minutes_left="1", outcome="loss", pnl_cents="-10"),
    ]
    limits = RiskLimits.from_config({"max_daily_loss_cents": 30})
    result = replay(rows, limits)
    assert result["blocked"] == 1
    assert result["blocked_by_limit"] == {"max_daily_loss_cents": 1}
