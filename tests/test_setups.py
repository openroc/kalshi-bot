"""Tests for the three alert setups."""

from __future__ import annotations

from conftest import make_context, series_from

from k15m.setups import evaluate_dip, evaluate_fade, evaluate_momentum

DIP = {
    "max_entry_cents": 15,
    "min_minutes_left": 4,
    "max_minutes_left": 8,
    "bounce_pct": 0.1,
    "bounce_window_s": 60,
    "min_bounce_from_low": True,
    "require_price_below_target": True,
}

MOMENTUM = {
    "move_pct": 0.15,
    "window_s": 45,
    "max_odds_move_cents": 3,
    "min_minutes_left": 5,
    "max_minutes_left": 12,
    "take_profit_cents": 12,
    "min_ask_cents": 3,
}

FADE = {
    "min_minutes_left": 10,
    "spike_pct": 0.03,
    "extreme_cents": 85,
    "cheap_cents": 15,
    "take_profit_cents": 15,
    "min_ask_cents": 3,
}


# ------------------------------------------------------------------ Setup A
def test_dip_fires_on_bounce_below_target(contract):
    now = 1500.0
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])
    ctx = make_context(contract, series, now, ask_yes=10, settings=DIP)
    candidate = evaluate_dip(ctx)
    assert candidate is not None
    assert candidate.direction == "YES"
    assert candidate.entry_ask == 10
    assert candidate.max_entry == 15
    assert candidate.take_profit_cents == 0  # hold to expiry


def test_dip_ignored_when_ask_too_high(contract):
    now = 1500.0
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])
    ctx = make_context(contract, series, now, ask_yes=16, settings=DIP)
    assert evaluate_dip(ctx) is None


def test_dip_ignored_when_price_above_target(contract):
    now = 1500.0
    series = series_from([(now - 120, 2655.0), (now - 30, 2656.0), (now, 2657.0)])
    ctx = make_context(contract, series, now, ask_yes=10, settings=DIP)
    assert evaluate_dip(ctx) is None


def test_dip_ignored_outside_time_window(contract):
    now = 1100.0  # 13.3 minutes left -> too early
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])
    ctx = make_context(contract, series, now, ask_yes=10, settings=DIP)
    assert evaluate_dip(ctx) is None


def test_dip_ignored_without_bounce(contract):
    now = 1500.0
    series = series_from([(now - 120, 2650.0), (now - 30, 2649.0), (now, 2648.0)])
    ctx = make_context(contract, series, now, ask_yes=10, settings=DIP)
    assert evaluate_dip(ctx) is None


# --------------------------------------------------- Setup A: dip guards
# The dip setup is held to expiry: it only pays when the settlement price
# is back at the target.  The three guards below make sure we do not alert
# on a deep hole that a small bounce cannot close.  They all default to 0
# (= no limit) so an old config keeps the old behaviour.
DIP_GUARDS = dict(
    DIP,
    min_entry_cents=5,
    max_gap_pct=0.25,
    min_bounce_vs_gap_ratio=0.5,
)


def test_dip_ignored_when_ask_too_cheap(contract):
    """A 3c contract is a lottery ticket, not a dip."""
    now = 1500.0
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])
    ctx = make_context(contract, series, now, ask_yes=3, settings=DIP_GUARDS)
    assert evaluate_dip(ctx) is None
    assert "too cheap to enter" in ctx.last_reason


def test_dip_ignored_when_gap_to_target_is_too_wide(contract):
    """The price is too far below the target to be recovered in one window."""
    now = 1500.0
    series = series_from([(now - 120, 2625.0), (now - 30, 2626.0), (now, 2630.0)])
    ctx = make_context(contract, series, now, ask_yes=10, settings=DIP_GUARDS)
    assert evaluate_dip(ctx) is None
    assert "away from target" in ctx.last_reason


def test_dip_ignored_when_bounce_does_not_cover_the_gap(contract):
    """
    The bounce clears the absolute threshold but is far too small relative
    to the hole the price still has to climb out of.
    """
    now = 1500.0
    # price 2643 -> gap to target 2651 is 0.302%, half of it is 0.151%,
    # but the 60s bounce is only 0.076%.
    series = series_from([(now - 120, 2640.0), (now - 30, 2641.0), (now, 2643.0)])
    settings = dict(DIP_GUARDS, bounce_pct=0.05, max_gap_pct=1.0)
    ctx = make_context(contract, series, now, ask_yes=10, settings=settings)
    assert evaluate_dip(ctx) is None
    assert "gap" in ctx.last_reason


def test_dip_fires_when_bounce_covers_the_gap(contract):
    """Same shape as above, but the bounce covers its share of the gap."""
    now = 1500.0
    series = series_from([(now - 120, 2640.0), (now - 30, 2641.0), (now, 2643.0)])
    settings = dict(DIP_GUARDS, bounce_pct=0.05, max_gap_pct=1.0, min_bounce_vs_gap_ratio=0.2)
    ctx = make_context(contract, series, now, ask_yes=10, settings=settings)
    candidate = evaluate_dip(ctx)
    assert candidate is not None
    assert candidate.numbers["gap_pct"] > 0.3
    assert candidate.numbers["required_bounce_pct"] <= candidate.numbers["bounce_pct"]


def test_dip_guards_are_off_when_not_configured(contract):
    """
    Backward compatibility: without the new keys the old behaviour stands,
    i.e. a deep dip with a small bounce still fires.
    """
    now = 1500.0
    # gap to target is 0.283% (> the 0.25% limit) but the bounce is 0.114%
    series = series_from([(now - 120, 2640.0), (now - 30, 2640.5), (now, 2643.5)])
    ctx = make_context(contract, series, now, ask_yes=10, settings=DIP)
    assert evaluate_dip(ctx) is not None

    # ... and the very same series is rejected once the guard is enabled.
    ctx2 = make_context(contract, series, now, ask_yes=10, settings=DIP_GUARDS)
    assert evaluate_dip(ctx2) is None
    assert "away from target" in ctx2.last_reason


# ------------------------------------------------------------------ Setup B
def _momentum_ctx(contract, now, odds_points, ask_yes=10, ask_no=90):
    series = series_from([(now - 60, 2650.0), (now, 2654.5)])
    ctx = make_context(contract, series, now, ask_yes=ask_yes, ask_no=ask_no, settings=MOMENTUM)
    for ts, ask in odds_points:
        ctx.odds.add(ts, ask)
    return ctx


def test_momentum_fires_on_move_with_lagging_odds(contract):
    now = 1600.0
    ctx = _momentum_ctx(contract, now, [(now - 45, 10), (now, 11)])
    candidate = evaluate_momentum(ctx)
    assert candidate is not None
    assert candidate.direction == "YES"
    assert candidate.take_profit_cents == 12
    assert candidate.tp_target == candidate.entry_ask + 12


def test_momentum_ignored_when_odds_already_moved(contract):
    now = 1600.0
    ctx = _momentum_ctx(contract, now, [(now - 45, 10), (now, 20)])
    assert evaluate_momentum(ctx) is None


def test_momentum_ignored_when_move_too_small(contract):
    now = 1600.0
    series = series_from([(now - 60, 2650.0), (now, 2650.5)])
    ctx = make_context(contract, series, now, ask_yes=10, settings=MOMENTUM)
    for ts, ask in [(now - 45, 10), (now, 11)]:
        ctx.odds.add(ts, ask)
    assert evaluate_momentum(ctx) is None


def test_momentum_respects_configured_max_entry(contract):
    """
    Without an explicit cap the entry is derived as 99 - take_profit, which
    would allow "risk 65c to make 12c".  A configured cap must win.
    """
    now = 1600.0
    series = series_from([(now - 60, 2650.0), (now, 2654.5)])
    settings = dict(MOMENTUM, max_entry_cents=40)
    ctx = make_context(contract, series, now, ask_yes=50, settings=settings)
    for ts, ask in [(now - 45, 50), (now, 51)]:
        ctx.odds.add(ts, ask)
    assert evaluate_momentum(ctx) is None
    assert "too high" in ctx.last_reason

    # The same setup at 30c still fires.
    ctx2 = make_context(contract, series, now, ask_yes=30, settings=settings)
    for ts, ask in [(now - 45, 30), (now, 31)]:
        ctx2.odds.add(ts, ask)
    candidate = evaluate_momentum(ctx2)
    assert candidate is not None
    assert candidate.entry_ask == 30


# ------------------------------------------------------------------ Setup C
def test_fade_buys_cheap_side_when_yes_is_extreme(contract):
    now = 1200.0  # 11.6 minutes left
    contract.yes_ask = 92
    contract.no_ask = 8
    series = series_from([(now - 30, 2655.0), (now, 2655.2)])
    ctx = make_context(contract, series, now, ask_yes=92, ask_no=8, settings=FADE)
    candidate = evaluate_fade(ctx)
    assert candidate is not None
    assert candidate.direction == "NO"
    assert candidate.entry_ask == 8
    assert candidate.max_entry == 15


def test_fade_ignored_when_mid_range(contract):
    now = 1200.0
    series = series_from([(now - 30, 2655.0), (now, 2655.2)])
    ctx = make_context(contract, series, now, ask_yes=50, ask_no=50, settings=FADE)
    assert evaluate_fade(ctx) is None


def test_fade_ignored_late_in_window(contract):
    now = 1700.0  # 3.3 minutes left
    contract.yes_ask = 92
    contract.no_ask = 8
    series = series_from([(now - 30, 2655.0), (now, 2655.2)])
    ctx = make_context(contract, series, now, ask_yes=92, ask_no=8, settings=FADE)
    assert evaluate_fade(ctx) is None
