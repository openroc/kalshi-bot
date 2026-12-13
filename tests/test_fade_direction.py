"""
The fade setup got a direction switch.

The recorded fades showed a clear split: the YES side was the losing half
(39 alerts, -281c) while the NO side was -85c over 23 alerts.  The setups
derive their direction from the market, so there was no way to switch one
side off from config.yaml; a setup block may now carry

    directions: ["NO"]

These tests pin down the new behaviour and the shipped configuration:

  * without the key both sides still fire (nothing changes by accident),
  * "directions: [NO]" blocks the YES side of the fade and of the scalp,
  * config.yaml keeps the NO-side whitelist, but the fade itself is
    switched off on every asset (see the review above).
"""

from __future__ import annotations

from conftest import make_context, series_from

from k15m.setups import allowed_directions, evaluate_fade, evaluate_momentum

FADE = {
    "min_minutes_left": 10,
    "spike_pct": 0.03,
    "extreme_cents": 85,
    "cheap_cents": 15,
    "take_profit_cents": 15,
    "min_ask_cents": 3,
}

MOMENTUM = {
    "move_pct": 0.15,
    "window_s": 45,
    "max_odds_move_cents": 3,
    "min_minutes_left": 5,
    "max_minutes_left": 12,
    "take_profit_cents": 12,
    "min_ask_cents": 3,
    "max_entry_cents": 40,
}


# ------------------------------------------------------------- the helper
def test_without_the_key_both_sides_are_allowed():
    assert allowed_directions({}) is None
    assert allowed_directions({"directions": None}) is None


def test_the_key_is_read_case_insensitively():
    assert allowed_directions({"directions": ["no"]}) == {"NO"}
    assert allowed_directions({"directions": "YES"}) == {"YES"}
    assert allowed_directions({"directions": ["YES", " no "]}) == {"YES", "NO"}


def test_an_empty_list_trades_neither_side():
    assert allowed_directions({"directions": []}) == set()


# ------------------------------------------------------------- the fade
def _fade_ctx(contract, now=1200.0, ask_yes=92, ask_no=8, settings=None):
    """A fade context: the underlying is above the target, the odds are extreme."""
    series = series_from([(now - 30, 2655.0), (now, 2655.2)])
    return make_context(
        contract,
        series,
        now,
        ask_yes=ask_yes,
        ask_no=ask_no,
        settings=settings or FADE,
    )


def test_the_fade_buys_the_cheap_side_by_default(contract):
    """Without the key nothing changes: the YES side still fires."""
    contract.yes_ask = 5
    contract.no_ask = 95
    ctx = _fade_ctx(contract, ask_yes=5, ask_no=95)
    candidate = evaluate_fade(ctx)
    assert candidate is not None
    assert candidate.direction == "YES"


def test_the_fade_trades_the_no_side_only(contract):
    contract.yes_ask = 92
    contract.no_ask = 8
    ctx = _fade_ctx(contract, settings=dict(FADE, directions=["NO"]))
    candidate = evaluate_fade(ctx)
    assert candidate is not None
    assert candidate.direction == "NO"


def test_the_fade_ignores_the_yes_side_when_it_is_disabled(contract):
    contract.yes_ask = 5
    contract.no_ask = 95
    ctx = _fade_ctx(contract, ask_yes=5, ask_no=95, settings=dict(FADE, directions=["NO"]))
    assert evaluate_fade(ctx) is None
    assert "direction YES" in ctx.last_reason


# ------------------------------------------------------------- the scalp
def test_the_scalp_ignores_the_disabled_side(contract):
    now = 1500.0
    series = series_from([(now - 60, 2650.0), (now, 2654.5)])
    ctx = make_context(
        contract,
        series,
        now,
        ask_yes=30,
        ask_no=70,
        settings=dict(MOMENTUM, directions=["NO"]),
    )
    for ts, ask in [(now - 45, 30), (now, 31)]:
        ctx.odds.add(ts, ask)
    assert evaluate_momentum(ctx) is None
    assert "direction YES" in ctx.last_reason


def test_the_scalp_still_trades_the_allowed_side(contract):
    now = 1500.0
    series = series_from([(now - 60, 2654.5), (now, 2650.0)])
    ctx = make_context(
        contract,
        series,
        now,
        ask_yes=70,
        ask_no=30,
        settings=dict(MOMENTUM, directions=["NO"]),
    )
    for ts, ask in [(now - 45, 70), (now, 71)]:
        ctx.odds.add(ts, ask)
    candidate = evaluate_momentum(ctx)
    assert candidate is not None
    assert candidate.direction == "NO"


# ------------------------------------------------------------- the config
def test_the_shipped_config_trades_the_no_side_only(config):
    """Every fade that is switched on may only trade the NO side."""
    for name in config.asset_names:
        fade = config.setup_cfg(name, "fade")
        if not fade.get("enabled"):
            continue
        assert fade.get("directions") == ["NO"], f"{name}.fade: {fade.get('directions')}"


def test_the_three_worst_assets_have_the_fade_switched_off(config):
    """xrp, sol and btc lost every recorded fade."""
    for name in ("btc", "sol", "xrp"):
        fade = config.setup_cfg(name, "fade")
        assert fade.get("enabled") is False, f"{name}.fade is still enabled"
        assert config.setup_enabled(name, "fade") is False


def test_the_fade_is_switched_off_on_every_asset(config):
    """
    The setup was downgraded one step further.

    The official settlement review of the recorded fades showed 78 alerts,
    a 20.5% hit rate against a 42.3% break-even rate and -443c in total,
    and replaying the real price paths gave a negative result for every
    take profit on the NO side.  The fade is therefore switched off
    everywhere; the code and the direction whitelist stay in place.
    """
    for name in config.asset_names:
        assert config.setup_enabled(name, "fade") is False, f"{name}.fade is still enabled"
        assert config.setup_cfg(name, "fade").get("enabled") is False, name


def test_the_fade_keeps_its_direction_whitelist(config):
    """Switching the fade back on must not resurrect the losing YES side."""
    for name in config.asset_names:
        fade = config.setup_cfg(name, "fade")
        assert fade.get("directions") == ["NO"], f"{name}.fade: {fade.get('directions')}"


def test_the_dip_take_profit_is_ten_cents_everywhere(config):
    """The dip take profit was raised from 5c to 10c."""
    for name in config.asset_names:
        assert int(config.setup_cfg(name, "dip")["take_profit_cents"]) == 10, name
        assert config.setting(name, "dip_tp") == 10, name
