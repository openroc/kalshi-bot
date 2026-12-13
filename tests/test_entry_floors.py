"""
The entry floors of the setups.

The scalp used to fire into any contract worth 3c or more.  A fixed +12c
take profit is nearly unreachable below 12c, so those entries were "dead"
contracts: the recorded scalp entries below 12c hit their target 0 times
out of 7 (-37c), while the entries from 12c up hit 10 of 11 times (+101c).

The 12c floor is an IN-SAMPLE split, not a proven edge - the sample is
small and the floor was picked after looking at the recorded alerts.
These tests pin the number down so it cannot drift unnoticed.
"""

from __future__ import annotations

from conftest import make_context, series_from

from k15m.setups import evaluate_momentum

MOMENTUM = {
    "move_pct": 0.15,
    "window_s": 45,
    "max_odds_move_cents": 3,
    "min_minutes_left": 5,
    "max_minutes_left": 12,
    "take_profit_cents": 12,
    "min_ask_cents": 12,
    "max_entry_cents": 40,
}


def _ctx(contract, now=1500.0, ask_yes=30):
    """A scalp context: the underlying moved and the odds followed."""
    series = series_from([(now - 60, 2650.0), (now, 2654.5)])
    ctx = make_context(
        contract,
        series,
        now,
        ask_yes=ask_yes,
        ask_no=100 - ask_yes,
        settings=MOMENTUM,
        setup="momentum",
    )
    for ts, ask in [(now - 45, ask_yes), (now, ask_yes + 1)]:
        ctx.odds.add(ts, ask)
    return ctx


# --------------------------------------------------------------- the setup
def test_the_scalp_ignores_a_cheap_entry(contract):
    """Below the floor there is no alert."""
    ctx = _ctx(contract, ask_yes=11)
    assert evaluate_momentum(ctx) is None
    assert "too cheap" in ctx.last_reason.lower()


def test_the_scalp_fires_at_the_floor(contract):
    """12c is allowed."""
    ctx = _ctx(contract, ask_yes=12)
    candidate = evaluate_momentum(ctx)
    assert candidate is not None
    assert candidate.entry_ask == 12


# --------------------------------------------------------------- the config
def test_every_scalp_has_the_twelve_cent_floor(config):
    """All nine assets must carry the same entry floor."""
    for name in config.asset_names:
        mom = config.setup_cfg(name, "momentum")
        assert int(mom.get("min_ask_cents", 0)) == 12, f"{name}.momentum: {mom.get('min_ask_cents')}"


def test_the_floor_is_reachable_within_the_entry_cap(config):
    """A floor above the entry cap would switch the setup off."""
    for name in config.asset_names:
        mom = config.setup_cfg(name, "momentum")
        floor = int(mom.get("min_ask_cents", 0))
        cap = int(mom.get("max_entry_cents", 99))
        assert floor <= cap, f"{name}.momentum: floor {floor}c above the cap {cap}c"
