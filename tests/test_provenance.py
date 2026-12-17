"""Where the numbers come from (P0-1 and P0-2).

The module makes two facts machine readable: which reference price settled a
contract, and that a take profit in the journal is a *model* fill and not a
fill.
"""

from __future__ import annotations

from k15m import provenance
from k15m.provenance import (
    CF_BENCHMARKS,
    DEPTH_RECORDED,
    FILL_MODEL_OPEN,
    FILL_MODEL_SETTLED,
    FILL_MODEL_TP_OBSERVED,
    FILL_MODEL_TP_TARGET,
    PROVENANCE_COLUMNS,
    PYTH_GOLD,
    PYTH_SILVER,
    classify_fill,
    fill_model_counts,
    source_for_asset,
    source_for_row,
    verify_fill_against_depth,
)


# ------------------------------------------------------- the settlement source
def test_the_crypto_series_settle_against_the_cf_benchmarks():
    assert source_for_asset("btc") is CF_BENCHMARKS
    assert source_for_asset("doge") is CF_BENCHMARKS


def test_the_metals_settle_against_a_pyth_index():
    assert source_for_asset("gold") is PYTH_GOLD
    assert source_for_asset("silver") is PYTH_SILVER


def test_the_bot_and_kalshi_never_read_the_same_reference():
    # This is the whole point of P0-2: the crypto series settle against the
    # CF Benchmarks RTI and the metals against Metal.Index.1OZGOLD/USD and
    # Metal.Index.SILVER/USD, while the bot reads the Pyth crypto feed and
    # Metal.XAU/USD / Metal.XAG/USD.
    for asset in ("btc", "eth", "gold", "silver"):
        assert source_for_asset(asset).same_reference is False


def test_the_row_is_keyed_by_the_asset_and_falls_back_to_the_ticker():
    assert source_for_row({"asset": "gold"}) is PYTH_GOLD
    assert source_for_row({"ticker": "KXSILVER15M-26DEC161200-15"}) is PYTH_SILVER
    assert source_for_row({"ticker": "KXBTC15M-26DEC161200-15"}) is CF_BENCHMARKS
    assert source_for_row({}) is CF_BENCHMARKS


# --------------------------------------------------------------- the fill model
def test_a_take_profit_at_the_target_is_a_model_fill():
    fill = classify_fill({
        "outcome": "tp",
        "tp_target_cents": "26",
        "entry_ask_cents": "14",
    })
    assert fill.model == FILL_MODEL_TP_TARGET
    assert fill.price_source == "target"
    assert fill.price_cents == 26
    assert fill.depth_verified is False
    assert fill.is_model_fill is True


def test_a_take_profit_at_the_observed_ask_is_still_a_model_fill():
    fill = classify_fill({
        "outcome": "tp",
        "tp_target_cents": "26",
        "odds_at_tp": "27",
    })
    assert fill.model == FILL_MODEL_TP_OBSERVED
    assert fill.price_cents == 27
    assert fill.depth_verified is False
    assert fill.is_model_fill is True


def test_a_settled_alert_is_not_a_fill():
    fill = classify_fill({"outcome": "win", "settlement_price": "2652.5"})
    assert fill.model == FILL_MODEL_SETTLED
    assert fill.is_model_fill is False


def test_an_open_alert_is_neither():
    fill = classify_fill({"outcome": ""})
    assert fill.model == FILL_MODEL_OPEN
    assert fill.is_model_fill is False


def test_the_depth_of_the_recorder_is_not_recorded():
    # The recorder writes the top of the book, not the levels.
    assert DEPTH_RECORDED is False
    assert "no order book levels" in provenance.DEPTH_REASON


# -------------------------------------------------------- the depth check
def test_without_a_depth_sample_the_fill_cannot_be_verified():
    fill = classify_fill({"outcome": "tp", "tp_target_cents": "26"})
    verdict = verify_fill_against_depth(fill, None)
    assert verdict["verdict"] == "unknown"


def test_a_depth_sample_that_is_too_small_is_not_fillable():
    fill = classify_fill({"outcome": "tp", "tp_target_cents": "26"})
    verdict = verify_fill_against_depth(
        fill, {"price_cents": 26, "size": 0}, contracts=1)
    assert verdict["verdict"] == "not_fillable"


def test_a_depth_sample_that_is_too_cheap_is_not_fillable():
    fill = classify_fill({"outcome": "tp", "tp_target_cents": "26"})
    verdict = verify_fill_against_depth(
        fill, {"price_cents": 25, "size": 10}, contracts=1)
    assert verdict["verdict"] == "not_fillable"


def test_a_depth_sample_with_size_is_fillable():
    fill = classify_fill({"outcome": "tp", "tp_target_cents": "26"})
    verdict = verify_fill_against_depth(
        fill, {"price_cents": 26, "size": 3}, contracts=1)
    assert verdict["verdict"] == "fillable"


# ---------------------------------------------------------- the sidecar columns
def test_the_provenance_columns_are_the_ones_of_the_sidecar():
    row = {"asset": "gold", "outcome": "tp", "tp_target_cents": "26"}
    annotated = provenance.annotate(row)
    assert tuple(annotated.keys()) == PROVENANCE_COLUMNS
    assert annotated["settlement_source"] == "Pyth - Gold"
    assert annotated["same_reference"] == "no"
    assert annotated["fill_model"] == FILL_MODEL_TP_TARGET


def test_the_fill_models_of_a_journal_are_counted():
    rows = [
        {"outcome": "tp", "tp_target_cents": "26"},
        {"outcome": "tp", "tp_target_cents": "26", "odds_at_tp": "27"},
        {"outcome": "win"},
        {"outcome": ""},
    ]
    counts = fill_model_counts(rows)
    assert counts[FILL_MODEL_TP_TARGET] == 1
    assert counts[FILL_MODEL_TP_OBSERVED] == 1
    assert counts[FILL_MODEL_SETTLED] == 1
    assert counts[FILL_MODEL_OPEN] == 1
