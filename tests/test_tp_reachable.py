"""A take profit must be reachable: a binary pays at most 100 cents.

The live log showed a Setup B alert like "Buy YES at 98c, take profit at
110c" -- a target that can never be filled, so the alert was a dead
instruction.  These tests pin the guard down.
"""

from __future__ import annotations

import asyncio

from conftest import make_context, series_from

from k15m.setups import MAX_PAYOUT_CENTS, evaluate_momentum

MOMENTUM = {
    "move_pct": 0.15,
    "window_s": 45,
    "max_odds_move_cents": 3,
    "min_minutes_left": 5,
    "max_minutes_left": 12,
    "take_profit_cents": 12,
    "min_ask_cents": 3,
}


def _momentum_ctx(contract, now, ask_yes=10, ask_no=90, settings=None):
    """A context whose underlying just moved +0.17% (enough for momentum)."""
    series = series_from([(now - 60, 2650.0), (now, 2654.5)])
    ctx = make_context(
        contract,
        series,
        now,
        ask_yes=ask_yes,
        ask_no=ask_no,
        settings=settings or MOMENTUM,
    )
    # The odds barely moved -> the "lagging odds" condition holds.
    ctx.odds.add(now - 45, ask_yes)
    ctx.odds.add(now, ask_yes)
    return ctx


def test_momentum_skips_entry_that_makes_take_profit_unreachable(contract):
    """98c entry + 12c take profit = 110c -> impossible, so no alert."""
    now = 1600.0
    ctx = _momentum_ctx(contract, now, ask_yes=98, ask_no=2)
    candidate = evaluate_momentum(ctx)
    assert candidate is None
    assert "too high for a 12c scalp" in ctx.last_reason
    assert "87c" in ctx.last_reason


def test_momentum_still_fires_at_a_reachable_entry(contract):
    now = 1600.0
    ctx = _momentum_ctx(contract, now, ask_yes=65, ask_no=35)
    candidate = evaluate_momentum(ctx)
    assert candidate is not None
    assert candidate.entry_ask == 65
    assert candidate.tp_target == 77
    assert candidate.tp_target < MAX_PAYOUT_CENTS


def test_momentum_max_entry_follows_the_take_profit(contract):
    """A bigger take profit means a lower allowed entry."""
    now = 1600.0
    settings = dict(MOMENTUM, take_profit_cents=20)
    ctx = _momentum_ctx(contract, now, ask_yes=85, settings=settings)
    assert evaluate_momentum(ctx) is None
    assert "79c" in ctx.last_reason


def test_momentum_max_entry_can_be_overridden(contract):
    now = 1600.0
    settings = dict(MOMENTUM, max_entry_cents=95)
    ctx = _momentum_ctx(contract, now, ask_yes=90, settings=settings)
    candidate = evaluate_momentum(ctx)
    assert candidate is not None
    assert candidate.entry_ask == 90


# ------------------------------------------------------------------ engine
def _engine_with_momentum(tmp_path, config, momentum_settings):
    """An engine that only has the gold momentum setup enabled."""
    from k15m.engine import Engine
    from k15m.kalshi import Contract
    from k15m.logbook import Logbook
    from k15m.settings_store import SettingsStore

    class FakeTelegram:
        def __init__(self) -> None:
            self.messages = []

        async def send(self, text: str, chat_id=None) -> bool:
            self.messages.append(text)
            return True

    for asset in ("gold", "silver"):
        for setup in ("dip", "fade"):
            config.raw["assets"][asset]["setups"][setup]["enabled"] = False
    # The risk limits of P0-4 are switched off for this test: it is about
    # the take profit of an alert at 90c, and a 40c trade limit would
    # simply refuse the alert before the take profit is even looked at.
    risk = config.raw.get("risk", {}) or {}
    for name in (
        "max_trade_cents",
        "max_open_exposure_cents",
        "max_total_exposure_cents",
        "max_daily_loss_cents",
        "max_daily_alerts",
    ):
        risk[name] = 0
    config.raw["risk"] = risk
    cfg = config.setup_cfg("gold", "momentum")
    cfg.update(momentum_settings)
    config.raw["assets"]["gold"]["setups"]["momentum"] = cfg

    contract = Contract(
        ticker="KXGOLD15M-26DEC091200-15",
        event_ticker="KXGOLD15M-26DEC091200",
        series_ticker="KXGOLD15M",
        target_price=2651.0,
        open_time=1000.0,
        close_time=1900.0,
        yes_bid=88,
        yes_ask=90,
        no_bid=10,
        no_ask=12,
    )
    now = 1500.0
    series = series_from([(now - 60, 2650.0), (now, 2654.5)])
    tg = FakeTelegram()
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=tg,
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": contract},
        series={"gold": series},
    )
    return engine, tg, now


def test_engine_downgrades_an_unreachable_take_profit_to_hold(tmp_path, config):
    """An explicit max_entry above the cap must not produce a dead target."""
    engine, tg, now = _engine_with_momentum(
        tmp_path, config, dict(MOMENTUM, max_entry_cents=95)
    )
    # Two ticks so the momentum setup has an odds history to compare against.
    asyncio.run(engine.tick(now - 45))
    fired = asyncio.run(engine.tick(now))

    assert len(fired) == 1
    assert "Take profit: hold to expiry" in tg.messages[0]
    assert "102" not in tg.messages[0]
    # The alert is still watched, just without a take-profit level.
    alert = list(engine._active.values())[0]
    assert alert.tp_target is None
    assert alert.tp_cents == 0
