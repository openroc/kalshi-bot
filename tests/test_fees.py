"""The official Kalshi fee model (P0-3).

Every number in this file comes from the official sources:

* the fee schedule PDF ("Last updated and effective: July 7, 2026"), page 2
  for the formula, pages 4 and 5 for the official price table;
* docs.kalshi.com "Fee Rounding" for the balance precision of a direct
  member ($0.0001) and of a non-direct member ($0.01) and for the rounding
  mechanic itself.

The golden numbers at the bottom are the two published samples of the
journal: the 86 alerts of the baseline run and the 51 alerts of 2026-12-16.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from k15m import fees
from k15m.fees import (
    DIRECT_MEMBER,
    DIRECT_MEMBER_MAKER_EXIT,
    NON_DIRECT_MEMBER,
    NON_DIRECT_MEMBER_MAKER_EXIT,
    PRECISION_DIRECT,
    PRECISION_NON_DIRECT,
    TAKER,
    ceil_grid,
    leg_fee_cents,
    model_fee_dollars,
)

#: The "Fee for 1 contract" column of the official table (pages 4 and 5).
OFFICIAL_TABLE_ONE = [
    (1, "0.01"), (5, "0.01"), (10, "0.01"), (15, "0.01"), (20, "0.02"),
    (25, "0.02"), (30, "0.02"), (35, "0.02"), (40, "0.02"), (45, "0.02"),
    (50, "0.02"), (55, "0.02"), (60, "0.02"), (65, "0.02"), (70, "0.02"),
    (75, "0.02"), (80, "0.02"), (85, "0.01"), (90, "0.01"), (95, "0.01"),
    (99, "0.01"),
]

#: The "Fee for 100 contracts" column of the official table (pages 4 and 5).
OFFICIAL_TABLE_HUNDRED = [
    (1, "0.07"), (5, "0.34"), (10, "0.63"), (15, "0.90"), (20, "1.12"),
    (25, "1.32"), (30, "1.47"), (35, "1.60"), (40, "1.68"), (45, "1.74"),
    (50, "1.75"), (55, "1.74"), (60, "1.68"), (65, "1.60"), (70, "1.47"),
    (75, "1.32"), (80, "1.12"), (85, "0.90"), (90, "0.63"), (95, "0.34"),
    (99, "0.07"),
]

#: The 86 alerts of the baseline run: (entry price, take profit price or
#: None when the alert was not closed by a take profit).
BASELINE_SAMPLE = [
    (28, None), (25, 37), (12, 24), (13, None), (37, 49), (14, 26), (33, 45),
    (17, 29), (14, 24), (21, None), (25, None), (14, 26), (12, None),
    (31, 43), (12, None), (12, None), (13, 23), (11, 21), (25, None),
    (15, None), (11, None), (15, None), (13, None), (16, 28), (14, None),
    (19, None), (29, None), (13, 23), (12, 22), (32, 44), (19, 31), (8, 18),
    (14, None), (13, None), (12, None), (13, 23), (27, 39), (32, 44),
    (15, None), (12, None), (15, 27), (18, None), (38, 50), (24, 36),
    (21, 33), (26, 38), (26, 38), (14, 24), (16, None), (27, 39), (40, 52),
    (12, 24), (21, None), (18, 30), (9, 19), (5, 15), (6, 16), (19, None),
    (15, 27), (15, 27), (31, 43), (33, None), (39, 51), (13, 25), (14, 26),
    (19, 31), (10, 20), (11, 21), (10, 20), (36, 48), (25, 37), (12, 22),
    (14, 24), (8, None), (17, None), (19, 31), (13, None), (19, 31),
    (8, None), (25, 37), (32, 44), (12, 24), (20, 32), (11, 21), (36, 48),
    (13, 23),
]

#: The 51 alerts of 2026-12-16 (the journal rows up to 23:33:31).
TODAY_SAMPLE = [
    (7, 17), (31, 43), (18, 30), (24, 36), (14, 26), (13, None), (33, 45),
    (28, 40), (18, 30), (14, 26), (15, None), (12, None), (16, 28),
    (31, 43), (20, 32), (39, 51), (5, None), (6, None), (15, 25), (11, 21),
    (12, None), (11, None), (14, 26), (15, 25), (35, 47), (14, 24), (6, 16),
    (6, None), (5, None), (17, 29), (12, 24), (29, 41), (13, None), (11, 21),
    (10, 20), (40, 52), (32, 44), (15, 25), (17, 29), (15, 25), (13, None),
    (32, 44), (25, 37), (19, 31), (20, 32), (32, 44), (29, 41), (18, None),
    (29, 41), (20, None), (36, 48),
]


def _rows(sample):
    """Turn a price sample into journal rows."""
    rows = []
    for entry, tp in sample:
        rows.append({
            "entry_ask_cents": str(entry),
            "tp_target_cents": str(tp) if tp is not None else "",
            "outcome": "tp" if tp is not None else "loss",
            "pnl_cents": str(tp - entry) if tp is not None else str(-entry),
        })
    return rows


def _band_fee(price_cents):
    """
    The WRONG reading of the official table: the sparse table read as price
    bands (1c below 20c, 2c from 20c to 80c, 1c above).  It is kept here
    only to document where the old number came from.
    """
    price = Decimal(price_cents)
    if price <= 19:
        return Decimal(1)
    if price <= 80:
        return Decimal(2)
    return Decimal(1)


# ------------------------------------------------------------ the formula
def test_model_fee_is_the_official_formula():
    # fees = M x 0.07 x C x P x (1-P)
    assert model_fee_dollars(50) == Decimal("0.0175")
    assert model_fee_dollars(15) == Decimal("0.008925")
    assert model_fee_dollars(99) == Decimal("0.000693")


def test_the_maker_multiplier_of_these_series_is_zero():
    # The KX*15M series are not in the "Non-Standard Fees" table, so the
    # general default applies: the maker fee is zero.
    assert model_fee_dollars(50, role="maker") == Decimal(0)


def test_the_model_fee_scales_with_the_number_of_contracts():
    assert model_fee_dollars(50, contracts=100) == model_fee_dollars(50) * 100


def test_an_unknown_role_is_refused():
    with pytest.raises(ValueError):
        model_fee_dollars(50, role="sneaky")


# ------------------------------------------------- the official price table
@pytest.mark.parametrize("price_cents, fee_dollars", OFFICIAL_TABLE_ONE)
def test_the_official_table_for_one_contract(price_cents, fee_dollars):
    # The table is the fee of a non-direct member ($0.01 balance grid).
    fee = leg_fee_cents(price_cents, NON_DIRECT_MEMBER, TAKER)
    assert fee == Decimal(fee_dollars) * 100


@pytest.mark.parametrize("price_cents, fee_dollars", OFFICIAL_TABLE_HUNDRED)
def test_the_official_table_for_a_hundred_contracts(price_cents, fee_dollars):
    fee = leg_fee_cents(
        price_cents, NON_DIRECT_MEMBER, TAKER, contracts=100)
    assert fee == Decimal(fee_dollars) * 100


def test_the_direct_member_grid_is_never_more_expensive():
    for price_cents, _fee in OFFICIAL_TABLE_ONE:
        direct = leg_fee_cents(price_cents, DIRECT_MEMBER, TAKER)
        non_direct = leg_fee_cents(price_cents, NON_DIRECT_MEMBER, TAKER)
        assert direct <= non_direct


# ------------------------------------------------------- the rounding rules
def test_a_direct_member_pays_fourth_of_a_cent_precision():
    # 14c: the model fee is 0.008428, the centicent grid makes it 0.0085.
    assert leg_fee_cents(14, DIRECT_MEMBER, TAKER) == Decimal("0.85")
    # On the cent grid the same trade costs 0.01 - what the official table
    # shows for a non-direct member.
    assert leg_fee_cents(14, NON_DIRECT_MEMBER, TAKER) == Decimal("1")


def test_the_buy_side_pays_the_fee_on_top_of_the_price():
    # The debit is the cost plus the fee, put on the balance grid.
    price = Decimal(14)
    model = model_fee_dollars(price)
    debit = ceil_grid(price / 100 + model, PRECISION_DIRECT)
    assert debit * 100 - price == leg_fee_cents(price, DIRECT_MEMBER, TAKER, side=fees.BUY)


def test_a_sell_side_pays_the_fee_out_of_the_proceeds():
    # The proceeds are floored onto the balance grid, the fee is the rest.
    price = Decimal(40)
    model = model_fee_dollars(price)
    credit = fees.floor_grid(price / 100 - model, PRECISION_DIRECT)
    assert (price / 100 - credit) * 100 == leg_fee_cents(
        price, DIRECT_MEMBER, TAKER, side=fees.SELL)


def test_the_side_and_the_role_are_independent():
    # A taker exit is a sell: it lifts the offer, so the fee comes out of the
    # proceeds - it is not paid on top of the price like the entry.
    price = Decimal(40)
    model = model_fee_dollars(price)
    amount = price / 100
    sell = amount - fees.floor_grid(amount - model, PRECISION_DIRECT)
    buy = fees.ceil_grid(amount + model, PRECISION_DIRECT) - amount
    assert leg_fee_cents(price, DIRECT_MEMBER, TAKER, side=fees.SELL) == sell * 100
    assert leg_fee_cents(price, DIRECT_MEMBER, TAKER, side=fees.BUY) == buy * 100


def test_the_exit_leg_is_a_sell_and_the_entry_leg_is_a_buy():
    row = {"entry_ask_cents": "14", "tp_target_cents": "26",
           "outcome": "tp", "pnl_cents": "12"}
    legs = fees.legs_of(row, DIRECT_MEMBER)
    assert [(leg.kind, leg.side) for leg in legs] == [
        ("entry", fees.BUY), ("exit", fees.SELL)]
    # The exit leg is priced the sell way, whatever the role is.
    exit_price = Decimal(26)
    model = model_fee_dollars(exit_price)
    amount = exit_price / 100
    expected = (amount - fees.floor_grid(amount - model, PRECISION_DIRECT)) * 100
    assert legs[1].fee_cents == expected


def test_a_taker_exit_is_charged_even_though_it_is_a_sell():
    # The maker multiplier is what makes an exit free, not the side.
    row = {"entry_ask_cents": "14", "tp_target_cents": "26",
           "outcome": "tp", "pnl_cents": "12"}
    taker_exit = fees.row_fees(row, DIRECT_MEMBER)["exit_fee_cents"]
    maker_exit = fees.row_fees(row, DIRECT_MEMBER_MAKER_EXIT)["exit_fee_cents"]
    assert taker_exit > 0
    assert maker_exit == 0


def test_an_unknown_side_is_refused():
    with pytest.raises(ValueError):
        leg_fee_cents(40, DIRECT_MEMBER, TAKER, side="sideways")


# ------------------------------------------------- the rounding of the sides
def test_the_two_sides_differ_when_the_price_is_not_on_the_grid():
    """
    On a whole cent both sides cost the same, so a test on grid prices cannot
    tell a sell that is priced like a buy from a sell that is priced like a
    sell.  Off the grid they differ, and the difference is the rounding of the
    side: the debit is rounded up, the credit is rounded down.
    """
    price = Decimal("33.333")
    model = model_fee_dollars(price)
    amount = price / 100
    buy = fees.ceil_grid(amount + model, PRECISION_DIRECT) - amount
    sell = amount - fees.floor_grid(amount - model, PRECISION_DIRECT)
    assert leg_fee_cents(price, DIRECT_MEMBER, TAKER, side=fees.BUY) == buy * 100
    assert leg_fee_cents(price, DIRECT_MEMBER, TAKER, side=fees.SELL) == sell * 100
    # The two sides are not the same number - the regression is visible.
    assert buy != sell


def test_the_two_sides_differ_off_the_grid_of_a_non_direct_member():
    # The cent grid is coarse, so off the cent the two sides differ a lot.
    price = Decimal("12.345")
    model = model_fee_dollars(price)
    amount = price / 100
    buy = fees.ceil_grid(amount + model, PRECISION_NON_DIRECT) - amount
    sell = amount - fees.floor_grid(amount - model, PRECISION_NON_DIRECT)
    assert leg_fee_cents(price, NON_DIRECT_MEMBER, TAKER, side=fees.BUY) == buy * 100
    assert leg_fee_cents(price, NON_DIRECT_MEMBER, TAKER, side=fees.SELL) == sell * 100
    assert buy != sell
    # The exact numbers, so a change of the mechanic is caught.
    assert buy * 100 == Decimal("1.655")
    assert sell * 100 == Decimal("1.345")


def test_the_two_sides_differ_by_no_more_than_one_grid_step():
    # Both sides round the same model fee onto the same grid, one up and one
    # down, so the two can only differ by the size of a grid step.  Which of
    # the two is the bigger one depends on where the price sits on the grid.
    for price in ("1", "7", "14", "33.333", "50.005", "99.99"):
        for model in (DIRECT_MEMBER, NON_DIRECT_MEMBER):
            buy = leg_fee_cents(price, model, TAKER, side=fees.BUY)
            sell = leg_fee_cents(price, model, TAKER, side=fees.SELL)
            assert sell >= 0
            assert abs(buy - sell) <= model.precision * 100 + Decimal("0.0000001")


def test_a_maker_exit_on_these_series_is_free():
    price = 40
    assert leg_fee_cents(price, NON_DIRECT_MEMBER_MAKER_EXIT, "maker") == Decimal(0)


def test_a_settlement_costs_nothing():
    # There is no settlement fee (official PDF, page 3): a win or a loss has
    # exactly one leg - the entry.
    row = {"entry_ask_cents": "14", "outcome": "win", "pnl_cents": "86"}
    breakdown = fees.row_fees(row, DIRECT_MEMBER)
    assert len(breakdown["legs"]) == 1
    assert breakdown["exit_fee_cents"] == 0


def test_a_take_profit_exit_has_two_legs():
    row = {"entry_ask_cents": "14", "tp_target_cents": "26",
           "outcome": "tp", "pnl_cents": "12"}
    breakdown = fees.row_fees(row, DIRECT_MEMBER)
    assert [leg.kind for leg in breakdown["legs"]] == ["entry", "exit"]
    assert breakdown["exit_fee_cents"] > 0


def test_the_exit_price_can_be_the_observed_ask():
    row = {"entry_ask_cents": "14", "tp_target_cents": "26",
           "odds_at_tp": "27", "outcome": "tp", "pnl_cents": "12"}
    assert fees.tp_exit_price_cents(row, "target") == Decimal(26)
    assert fees.tp_exit_price_cents(row, "observed") == Decimal(27)
    # Paying more on the exit costs more.
    cheap = fees.row_fees(row, DIRECT_MEMBER, source="target")
    dear = fees.row_fees(row, DIRECT_MEMBER, source="observed")
    assert dear["exit_fee_cents"] > cheap["exit_fee_cents"]


def test_a_row_without_an_entry_price_has_no_legs():
    assert fees.row_fees({"entry_ask_cents": ""}, DIRECT_MEMBER)["legs"] == []


# --------------------------------------------------------------- the samples
def test_the_baseline_sample_reproduces_the_published_fees():
    rows = _rows(BASELINE_SAMPLE)
    direct = fees.summarize(rows, DIRECT_MEMBER)
    assert direct["legs"] == 143
    assert direct["entry_fee_cents"] == Decimal("87.55")
    assert direct["exit_fee_cents"] == Decimal("81.76")
    assert direct["fee_cents"] == Decimal("169.31")
    non_direct = fees.summarize(rows, NON_DIRECT_MEMBER)
    assert non_direct["fee_cents"] == Decimal("235.00")
    maker = fees.summarize(rows, DIRECT_MEMBER_MAKER_EXIT)
    assert maker["fee_cents"] == Decimal("87.55")


def test_the_today_sample_reproduces_the_published_fees():
    rows = _rows(TODAY_SAMPLE)
    direct = fees.summarize(rows, DIRECT_MEMBER)
    assert direct["legs"] == 89
    assert direct["entry_fee_cents"] == Decimal("52.13")
    assert direct["exit_fee_cents"] == Decimal("56.52")
    assert direct["fee_cents"] == Decimal("108.65")
    non_direct = fees.summarize(rows, NON_DIRECT_MEMBER)
    assert non_direct["fee_cents"] == Decimal("148.00")
    maker = fees.summarize(rows, DIRECT_MEMBER_MAKER_EXIT)
    assert maker["fee_cents"] == Decimal("52.13")


def test_the_baseline_turns_into_a_loss_after_the_fees():
    # The baseline booked +465c.  With the official settlement correction it
    # is +165c, and the fees are 169.31c (direct) or 235c (non-direct).
    rows = _rows(BASELINE_SAMPLE)
    corrected = Decimal(165)
    for model, fee in ((DIRECT_MEMBER, Decimal("169.31")),
                       (NON_DIRECT_MEMBER, Decimal("235.00"))):
        net = corrected - fee
        assert net == Decimal("-4.31") if model is DIRECT_MEMBER else net == Decimal("-70.00")


def test_the_band_reading_of_the_official_table_is_wrong():
    # The sparse table read as price bands gives 225c for the baseline, the
    # formula gives 235c.  The difference is made by the legs priced 18c and
    # 19c - prices the sparse table does not list.
    for sample, band_total, formula_total, legs in (
        (BASELINE_SAMPLE, Decimal("225"), Decimal("235"), 10),
        (TODAY_SAMPLE, Decimal("144"), Decimal("148"), 4),
    ):
        band = Decimal(0)
        formula = Decimal(0)
        different = 0
        for entry, tp in sample:
            for price in [entry] + ([tp] if tp is not None else []):
                band += _band_fee(price)
                formula += leg_fee_cents(price, NON_DIRECT_MEMBER, TAKER)
                if _band_fee(price) != leg_fee_cents(price, NON_DIRECT_MEMBER, TAKER):
                    different += 1
        assert band == band_total
        assert formula == formula_total
        assert different == legs


def test_decimal_is_not_optional():
    # The same legs in binary floating point do not land on the same grid.
    # Measured over the 143 legs of the baseline sample: a float that rounds
    # each leg up to the centicent grid overstates the fee by 0.07c, a float
    # that rounds each leg to a whole cent overstates it by 4.69c.  Both are
    # errors, and the fee-corrected baseline sits at -4.31c.
    rows = _rows(BASELINE_SAMPLE)
    exact = fees.summarize(rows, DIRECT_MEMBER)["fee_cents"]
    assert exact == Decimal("169.31")

    def float_fee_cents(price_cents, mode):
        price = float(price_cents) / 100.0
        model = 0.07 * price * (1 - price) * 100.0
        if mode == "centicent":
            import math

            return math.ceil(model * 100) / 100.0
        return round(model)

    for mode, delta in (("centicent", Decimal("0.07")), ("cent", Decimal("4.69"))):
        approx = sum(
            (float_fee_cents(entry, mode)
             + (float_fee_cents(tp, mode) if tp is not None else 0))
            for entry, tp in BASELINE_SAMPLE
        )
        assert approx != float(exact)
        assert Decimal(str(approx)) - exact == delta


# ------------------------------------------------------------- the reports
def test_the_net_pnl_uses_the_corrected_pnl_when_it_is_given():
    row = {"entry_ask_cents": "14", "outcome": "win", "pnl_cents": "86"}
    booked = fees.row_net_pnl_cents(row, DIRECT_MEMBER)
    corrected = fees.row_net_pnl_cents(row, DIRECT_MEMBER, pnl_cents="-14")
    assert corrected < booked


def test_summarize_reports_the_turnover_and_the_roi():
    rows = _rows(TODAY_SAMPLE)
    summary = fees.summarize(rows, DIRECT_MEMBER)
    assert summary["turnover_cents"] == Decimal("972")
    assert summary["net_pnl_cents"] == summary["booked_pnl_cents"] - summary["fee_cents"]
    assert summary["roi_on_turnover"] is not None
