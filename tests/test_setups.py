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
