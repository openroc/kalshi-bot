"""The read-only settlement reconciliation (bot verdict vs. Kalshi's result)."""

from __future__ import annotations

import csv

import pytest

from k15m.logbook import HEADERS
from k15m.reconcile import (
    bot_winning_side,
    compare_row,
    fetch_markets,
    format_reconciliation,
    format_summary,
    official_result,
    official_target,
    summarize,
    traded_side,
    write_csv,
)


def _row(**kwargs):
    row = {key: "" for key in HEADERS}
    row.update({k: str(v) for k, v in kwargs.items()})
    return row


def _market(**kwargs):
    market = {"status": "finalized", "result": "no", "floor_strike": 100.0}
    market.update(kwargs)
    return market


# ------------------------------------------------------------- verdicts

def test_traded_side_reads_the_direction():
    assert traded_side(_row(direction="YES")) == "yes"
    assert traded_side(_row(direction="no")) == "no"
    assert traded_side(_row(direction="")) is None


def test_bot_verdict_mirrors_the_engine_comparison():
    # YES wins at or above the target.
    assert bot_winning_side(_row(direction="YES", outcome="win",
                                 settlement_price=100.0, target_price=100.0)) == "yes"
    assert bot_winning_side(_row(direction="YES", outcome="loss",
                                 settlement_price=99.9, target_price=100.0)) == "no"
    # A NO position wins when the price is below the target - and then the
    # winning side is the NO side the bot bought.
    assert bot_winning_side(_row(direction="NO", outcome="win",
                                 settlement_price=99.9, target_price=100.0)) == "no"
    assert bot_winning_side(_row(direction="NO", outcome="loss",
                                 settlement_price=100.0, target_price=100.0)) == "yes"


def test_bot_verdict_is_empty_for_a_take_profit_exit():
    # A tp exit was closed before the expiry, so it carries no verdict.
    assert bot_winning_side(_row(direction="YES", outcome="tp",
                                 settlement_price=100.0, target_price=100.0)) is None


def test_bot_verdict_is_empty_without_a_price():
    assert bot_winning_side(_row(direction="YES", outcome="win",
                                 settlement_price="", target_price=100.0)) is None


def test_official_result_and_target():
    assert official_result(_market(result="yes")) == "yes"
    assert official_result(_market(result="NO")) == "no"
    assert official_result(_market(result=None)) is None
    assert official_result(_market(result="")) is None
    assert official_target(_market(floor_strike=3725.5)) == 3725.5
    # cap_strike is only the fallback
    assert official_target(_market(floor_strike=None, cap_strike=12.5)) == 12.5
    assert official_target(_market(floor_strike=None, cap_strike=None)) is None


# ------------------------------------------------------------ comparison

def test_compare_row_marks_a_matching_verdict():
    row = _row(direction="NO", outcome="loss", entry_ask_cents=13,
               pnl_cents=-13, settlement_price=100.5, target_price=100.0,
               ticker="KXTEST-1", asset="btc", setup="fade")
    result = compare_row(row, _market(result="yes", floor_strike=100.0))
    assert result["bot_side"] == "yes"
    assert result["official_side"] == "yes"
    assert result["match"] is True
    assert result["booked_pnl_cents"] == -13
    assert result["corrected_pnl_cents"] == -13
    assert result["target_match"] is True
    assert result["basis_gap_pct"] == pytest.approx(0.5)


def test_compare_row_fixes_a_misjudged_loss():
    # The bot booked a loss, Kalshi settled it the other way: the P/L has to
    # be corrected to what the official result would have paid.
    row = _row(direction="NO", outcome="loss", entry_ask_cents=13,
               pnl_cents=-13, settlement_price=100.5, target_price=100.0,
               ticker="KXTEST-1")
    result = compare_row(row, _market(result="no", floor_strike=100.0))
    assert result["bot_side"] == "yes"
    assert result["official_side"] == "no"
    assert result["match"] is False
    assert result["corrected_pnl_cents"] == 87.0


def test_compare_row_fixes_a_misjudged_win():
    row = _row(direction="YES", outcome="win", entry_ask_cents=13,
               pnl_cents=87, settlement_price=100.5, target_price=100.0,
               ticker="KXTEST-1")
    result = compare_row(row, _market(result="no", floor_strike=100.0))
    assert result["match"] is False
    assert result["corrected_pnl_cents"] == -13.0


def test_compare_row_without_an_official_result_has_no_verdict():
    row = _row(direction="YES", outcome="win", entry_ask_cents=13, pnl_cents=87,
               settlement_price=100.5, target_price=100.0, ticker="KXTEST-1")
    result = compare_row(row, {"status": "active"})
    assert result["match"] is None
    assert result["official_side"] == ""
    assert result["corrected_pnl_cents"] == 87


def test_compare_row_keeps_a_different_target_visible():
    row = _row(direction="YES", outcome="win", entry_ask_cents=13, pnl_cents=87,
               settlement_price=100.5, target_price=100.0, ticker="KXTEST-1")
    result = compare_row(row, _market(result="yes", floor_strike=100.2))
    assert result["target_match"] is False
    assert result["kalshi_target"] == 100.2


def test_compare_row_keeps_a_lookup_error():
    row = _row(direction="YES", outcome="win", ticker="KXTEST-1")
    result = compare_row(row, {"_error": "boom"})
    assert result["error"] == "boom"
    assert result["official_side"] == ""


# ------------------------------------------------------------- summary

def _two_comparisons():
    agree = compare_row(
        _row(direction="NO", outcome="loss", entry_ask_cents=13, pnl_cents=-13,
             settlement_price=100.5, target_price=100.0, asset="btc", setup="fade",
             ticker="KXTEST-1"),
        _market(result="yes"),
    )
    disagree = compare_row(
        _row(direction="NO", outcome="loss", entry_ask_cents=13, pnl_cents=-13,
             settlement_price=100.5, target_price=100.0, asset="gold", setup="fade",
             ticker="KXTEST-2"),
        _market(result="no"),
    )
    return [agree, disagree]


def test_summary_counts_agreements_and_disagreements():
    summary = summarize(_two_comparisons())
    assert summary["settled_checked"] == 2
    assert summary["agree"] == 1
    assert summary["disagree"] == 1
    assert summary["booked_pnl_cents"] == -26
    assert summary["corrected_pnl_cents"] == 74
    assert summary["by_asset"]["btc"]["agree"] == 1
    assert summary["by_asset"]["gold"]["disagree"] == 1


def test_summary_counts_take_profit_direction():
    tp = compare_row(
        _row(direction="YES", outcome="tp", entry_ask_cents=13, pnl_cents=15,
             ticker="KXTEST-3", asset="btc", setup="fade"),
        _market(result="yes"),
    )
    summary = summarize([tp])
    assert summary["tp_rows"] == 1
    assert summary["tp_direction_right"] == 1
    assert summary["tp_direction_wrong"] == 0
    assert summary["settled_checked"] == 0


def test_take_profit_counterfactual_uses_the_official_result():
    # The position was closed at the target for +15c, but it would have
    # expired worthless: the take-profit rule is what saved this trade.
    tp = compare_row(
        _row(direction="YES", outcome="tp", entry_ask_cents=13, pnl_cents=15,
             ticker="KXTEST-3", asset="btc", setup="fade"),
        _market(result="no"),
    )
    assert tp["expiry_pnl_if_held_cents"] == -13.0
    summary = summarize([tp])
    assert summary["tp_direction_wrong"] == 1
    assert summary["tp_booked_pnl_cents"] == 15
    assert summary["tp_held_pnl_cents"] == -13
    assert summary["tp_saved_cents"] == 28
    assert summary["journal_total_pnl_cents"] == 15


def test_a_take_profit_exit_has_no_verdict_of_its_own():
    tp = compare_row(
        _row(direction="YES", outcome="tp", entry_ask_cents=13, pnl_cents=15,
             ticker="KXTEST-3"),
        _market(result="yes"),
    )
    assert tp["match"] is None
    assert tp["bot_side"] == ""


def test_format_reconciliation_shows_the_mismatch():
    text = "\n".join(format_reconciliation(_two_comparisons()))
    assert "MISMATCH" in text
    assert "KXTEST-1" in text and "KXTEST-2" in text


def test_a_contract_that_is_not_finalized_yet_is_pending_not_wrong():
    # Kalshi has not published the result yet: the row cannot be judged, it
    # is not a mismatch and not a lookup error.
    row = compare_row(
        _row(direction="YES", outcome="loss", entry_ask_cents=11, pnl_cents=-11,
             ticker="KXTEST-4", asset="sol", setup="fade"),
        {"status": "closed"},
    )
    assert row["match"] is None
    assert row["official_side"] == ""
    summary = summarize([row])
    assert summary["pending"] == 1
    assert summary["pending_pnl_cents"] == -11
    assert summary["disagree"] == 0
    assert summary["errors"] == 0
    # It still counts in the journal total.
    assert summary["journal_total_pnl_cents"] == -11


def test_format_summary_reports_the_two_pnl_numbers():
    text = "\n".join(format_summary(summarize(_two_comparisons())))
    assert "settled P/L (booked)" in text
    assert "settled P/L (official)" in text
    assert "journal total P/L" in text


# ------------------------------------------------------------ sidecar csv

def test_write_csv_leaves_the_journal_alone(tmp_path):
    import os

    journal = tmp_path / "alerts.csv"
    journal.write_text("alert_ts,ticker\n1,2\n", encoding="utf-8")
    before = journal.read_text(encoding="utf-8")
    out = tmp_path / "reconciliation.csv"
    write_csv(out, _two_comparisons())
    assert journal.read_text(encoding="utf-8") == before
    with out.open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2
    assert rows[0]["match"] == "True"
    assert rows[1]["match"] == "False"


# ------------------------------------------------------------- the fees
def test_the_fee_columns_are_appended_at_the_end():
    """
    The columns that were there before keep their name, their order and their
    meaning - the fee columns are added behind them, so an older consumer of
    the sidecar keeps working.  Behind the fee columns come the provenance
    columns and the depth columns, in that order.
    """
    old = [
        "alert_ts_iso", "asset", "setup", "ticker", "direction", "entry_ask_cents",
        "outcome", "booked_pnl_cents", "corrected_pnl_cents", "expiry_pnl_if_held_cents",
        "settlement_price", "journal_target", "kalshi_target", "target_match",
        "bot_side", "official_side", "match", "basis_gap_pct", "market_status", "error",
    ]
    result = compare_row(
        _row(direction="NO", outcome="loss", entry_ask_cents=13, pnl_cents=-13,
             settlement_price=100.5, target_price=100.0, ticker="KXTEST-1"),
        _market(result="yes", floor_strike=100.0),
    )
    keys = list(result.keys())
    assert keys[:len(old)] == old
    fee_columns = [
        "fee_entry_cents_direct",
        "fee_exit_cents_direct",
        "fee_total_cents_direct",
        "net_pnl_cents_direct",
        "net_expiry_pnl_cents_direct",
        "fee_total_cents_non_direct",
        "net_pnl_cents_non_direct",
        "fee_total_cents_direct_maker_exit",
        "net_pnl_cents_direct_maker_exit",
    ]
    assert keys[len(old):len(old) + len(fee_columns)] == fee_columns
    # The provenance columns come after the fee columns.
    from k15m.provenance import PROVENANCE_COLUMNS

    assert keys[len(old) + len(fee_columns):len(old) + len(fee_columns) + len(PROVENANCE_COLUMNS)] == list(
        PROVENANCE_COLUMNS
    )
    # The depth columns are the last ones.
    assert keys[-8:] == [
        "depth_entry_recorded",
        "depth_entry_price_cents",
        "depth_entry_size",
        "depth_exit_recorded",
        "depth_exit_price_cents",
        "depth_exit_size",
        "depth_fill_verdict",
        "depth_fill_note",
    ]


def test_a_settled_row_carries_the_fee_of_the_entry_leg_only():
    # A position that is held to the expiry has one leg and no settlement fee.
    result = compare_row(
        _row(direction="NO", outcome="loss", entry_ask_cents=13, pnl_cents=-13,
             settlement_price=100.5, target_price=100.0, ticker="KXTEST-1"),
        _market(result="yes", floor_strike=100.0),
    )
    assert result["fee_entry_cents_direct"] == 0.8
    assert result["fee_exit_cents_direct"] == 0.0
    assert result["fee_total_cents_direct"] == 0.8
    assert result["net_pnl_cents_direct"] == -13.8
    # The non-direct member pays on the cent grid: 1c for a 13c entry.
    assert result["fee_total_cents_non_direct"] == 1.0
    assert result["net_pnl_cents_non_direct"] == -14.0


def test_a_take_profit_exit_carries_the_fee_of_both_legs():
    result = compare_row(
        _row(direction="YES", outcome="tp", entry_ask_cents=13, pnl_cents=15,
             tp_target_cents=28, ticker="KXTEST-3"),
        _market(result="no"),
    )
    assert result["fee_entry_cents_direct"] == 0.8
    assert result["fee_exit_cents_direct"] == 1.42
    assert result["fee_total_cents_direct"] > result["fee_entry_cents_direct"]
    assert result["net_pnl_cents_direct"] == 15 - result["fee_total_cents_direct"]


def test_the_counterfactual_of_a_take_profit_has_no_exit_leg():
    # Held to the expiry is a settlement: the entry leg only, and never the
    # fee of the exit that did not happen.
    result = compare_row(
        _row(direction="YES", outcome="tp", entry_ask_cents=13, pnl_cents=15,
             tp_target_cents=28, ticker="KXTEST-3"),
        _market(result="no"),
    )
    assert result["expiry_pnl_if_held_cents"] == -13.0
    assert result["net_expiry_pnl_cents_direct"] == -13 - result["fee_entry_cents_direct"]
    assert result["net_expiry_pnl_cents_direct"] != result["net_pnl_cents_direct"]


def test_the_summary_reports_what_the_sample_is_worth_after_the_fee():
    tp = compare_row(
        _row(direction="YES", outcome="tp", entry_ask_cents=13, pnl_cents=15,
             tp_target_cents=28, ticker="KXTEST-3", asset="btc", setup="fade"),
        _market(result="no"),
    )
    summary = summarize([tp])
    assert summary["tp_net_booked_cents_direct"] == tp["net_pnl_cents_direct"]
    assert summary["tp_net_held_cents_direct"] == tp["net_expiry_pnl_cents_direct"]
    text = "\n".join(format_summary(summary))
    assert "after the official fee" in text
    assert "held to the expiry, entry leg only" in text


def test_the_summary_names_the_sidecar_the_numbers_come_from():
    summary = summarize(_two_comparisons())
    summary["sidecar"] = "logs/reconciliation.csv"
    text = "\n".join(format_summary(summary))
    assert "logs/reconciliation.csv" in text


# ------------------------------------------------------------- fetching

def test_fetch_markets_never_raises(tmp_path):
    import asyncio

    class FakeClient:
        def __init__(self):
            self.calls = []

        async def get_market(self, ticker):
            self.calls.append(ticker)
            if ticker == "bad":
                raise RuntimeError("boom")
            return _market(result="yes")

    client = FakeClient()
    markets = asyncio.run(fetch_markets(client, ["a", "bad", "b"], delay_s=0))
    assert client.calls == ["a", "bad", "b"]
    assert markets["a"]["result"] == "yes"
    assert "boom" in markets["bad"]["_error"]


