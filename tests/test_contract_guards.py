"""
The per-contract guards: one setup per contract, and the open exposure cap.

The journal showed two setups stacking on the same contract - once even with
opposite directions, which is contradictory advice (buy NO at 15c and buy YES
at 98c on the same contract).  Two guards close that hole:

  * ``risk.one_setup_per_contract`` - while a contract carries an open
    alert, the other setups do not alert on it,
  * ``risk.max_open_exposure_cents`` - the open exposure of an asset (the
    sum of the entry prices of its open alerts) is capped.

Both are off by default, and the first alert of an asset always goes
through: the cap limits the *additional* ones, so a single position can
never be blocked by its own size.
"""

from __future__ import annotations

import asyncio

import pytest
from conftest import series_from

from k15m.engine import Engine
from k15m.kalshi import Contract
from k15m.logbook import Logbook
from k15m.settings_store import SettingsStore
from k15m.setups import Candidate


class FakeTelegram:
    def __init__(self) -> None:
        self.messages = []

    async def send(self, text: str, chat_id=None) -> bool:
        self.messages.append(text)
        return True


def _contract(asset: str, close_time: float, tag: str = "15") -> Contract:
    return Contract(
        ticker=f"KX{asset.upper()}15M-26DEC091200-{tag}",
        event_ticker=f"KX{asset.upper()}15M-26DEC091200",
        series_ticker=f"KX{asset.upper()}15M",
        target_price=2651.0,
        open_time=close_time - 900.0,
        close_time=close_time,
        yes_bid=8,
        yes_ask=10,
        no_bid=90,
        no_ask=92,
        volume=500,
    )


def _series(now: float):
    return series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])


def _fake_evaluator(entry=10, direction="YES"):
    """A setup that always wants to fire - so the guards are what we test."""

    def evaluate(ctx):
        return Candidate(
            asset=ctx.asset,
            setup=ctx.setup,
            direction=direction,
            entry_ask=entry,
            max_entry=entry + 5,
            take_profit_cents=0,
            target_price=ctx.contract.target_price,
            price_at_alert=ctx.price,
            minutes_left=ctx.minutes_left,
            reasons=["fake"],
        )

    return evaluate


def _only(config, assets=("gold",), setups=("dip", "momentum")) -> None:
    """Enable the listed setups on the listed assets, nothing else."""
    for name in list(config.raw["assets"]):
        cfg = config.raw["assets"][name]
        for setup in ("dip", "momentum", "fade"):
            cfg["setups"].setdefault(setup, {})["enabled"] = setup in setups and name in assets
        cfg["enabled"] = name in assets


def _engine(config, tmp_path, now=1500.0, assets=("gold",), entries=None):
    contracts = {name: _contract(name, 1900.0) for name in assets}
    series = {name: _series(now) for name in assets}
    config.raw["risk"]["max_alerts_per_window"] = 0     # isolate the guards
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=FakeTelegram(),
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts=contracts,
        series=series,
        clock=lambda: now,
    )
    return engine


def _refresh(engine, now, assets=("gold", "silver")) -> None:
    """Fresh prices - a price feed older than 90s is stale and stops the bot."""
    for name in assets:
        if name in engine.series:
            engine.series[name] = _series(now)


def _evaluators(monkeypatch, entries=None):
    """dip and momentum always fire; the entry price is per setup."""
    entries = entries or {"dip": 10, "momentum": 10}
    monkeypatch.setattr(
        "k15m.engine.EVALUATORS",
        {
            "dip": _fake_evaluator(entries.get("dip", 10), "YES"),
            "momentum": _fake_evaluator(entries.get("momentum", 10), "NO"),
        },
    )


# --------------------------------------------------------------- the basics
def test_the_shipped_contract_guards(config):
    """
    The guards that belong to the contract itself are still off.

    The risk limits of P0-4 are on since 2026-12-17, but they are a
    different thing: they limit the *size* of the book, not the number of
    setups that may alert on one contract.
    """
    risk = config.get("risk", {}) or {}
    assert risk.get("one_setup_per_contract", False) is False
    # The exposure cap of P0-4: 40c per asset.
    assert int(risk.get("max_open_exposure_cents", 0)) == 40


def test_two_setups_may_stack_on_one_contract_by_default(config, tmp_path, monkeypatch):
    """Without the guard, the second setup alerts on the same contract."""
    _only(config, assets=("gold",), setups=("dip", "momentum"))
    _evaluators(monkeypatch)
    engine = _engine(config, tmp_path)
    asyncio.run(engine.tick(1500.0))
    assert len(engine.telegram.messages) == 1
    # Move past the 120s per-asset cooldown, so the second setup is only
    # stopped by the guard (if it is on).
    _refresh(engine, 1621.0, ("gold",))
    asyncio.run(engine.tick(1621.0))
    assert len(engine.telegram.messages) == 2


# ------------------------------------------------- one setup per contract
def test_the_guard_keeps_the_first_setup_on_a_contract(config, tmp_path, monkeypatch):
    """The second setup on the same contract is refused - and says why."""
    _only(config, assets=("gold",), setups=("dip", "momentum"))
    _evaluators(monkeypatch)
    config.raw["risk"]["one_setup_per_contract"] = True
    engine = _engine(config, tmp_path)
    asyncio.run(engine.tick(1500.0))
    assert len(engine.telegram.messages) == 1
    _refresh(engine, 1621.0, ("gold",))
    asyncio.run(engine.tick(1621.0))
    assert len(engine.telegram.messages) == 1
    assert engine._watch_reasons["gold"]["momentum"] == (
        "another setup already alerted on this contract"
    )


def test_the_guard_looks_at_the_open_alerts_of_that_contract(config, tmp_path, monkeypatch):
    """A closed alert frees the contract again."""
    _only(config, assets=("gold",), setups=("dip", "momentum"))
    _evaluators(monkeypatch)
    config.raw["risk"]["one_setup_per_contract"] = True
    engine = _engine(config, tmp_path)
    asyncio.run(engine.tick(1500.0))
    assert len(engine.telegram.messages) == 1
    # The alert is settled and leaves the open set.
    engine._active.clear()
    _refresh(engine, 1621.0, ("gold",))
    asyncio.run(engine.tick(1621.0))
    assert len(engine.telegram.messages) == 2


# ------------------------------------------------------- the exposure cap
def test_the_cap_refuses_the_second_alert_of_an_asset(config, tmp_path, monkeypatch):
    """The open exposure of the asset is already too high."""
    _only(config, assets=("gold",), setups=("dip", "momentum"))
    _evaluators(monkeypatch, {"dip": 10, "momentum": 10})
    config.raw["risk"]["max_open_exposure_cents"] = 15
    engine = _engine(config, tmp_path)
    asyncio.run(engine.tick(1500.0))
    assert len(engine.telegram.messages) == 1
    _refresh(engine, 1621.0, ("gold",))
    asyncio.run(engine.tick(1621.0))
    assert len(engine.telegram.messages) == 1
    assert engine._watch_reasons["gold"]["momentum"] == (
        "open exposure 10c + 10c > cap 15c"
    )


def test_the_first_alert_is_never_blocked_by_its_own_size(config, tmp_path, monkeypatch):
    """
    A single position is never refused.

    The cap only limits the *additional* alerts, so an entry that is bigger
    than the whole cap still goes through when it is the first one.
    """
    _only(config, assets=("gold",), setups=("dip", "momentum"))
    _evaluators(monkeypatch, {"dip": 20, "momentum": 20})
    config.raw["risk"]["max_open_exposure_cents"] = 5
    engine = _engine(config, tmp_path)
    asyncio.run(engine.tick(1500.0))
    assert len(engine.telegram.messages) == 1


def test_the_cap_is_counted_per_asset(config, tmp_path, monkeypatch):
    """The exposure of gold does not block silver."""
    _only(config, assets=("gold", "silver"), setups=("dip", "momentum"))
    _evaluators(monkeypatch, {"dip": 10, "momentum": 10})
    config.raw["risk"]["max_open_exposure_cents"] = 15
    engine = _engine(config, tmp_path, assets=("gold", "silver"))
    asyncio.run(engine.tick(1500.0))
    # gold fires (10c), silver fires as well - its own exposure is zero.
    assert len(engine.telegram.messages) == 2
    _refresh(engine, 1621.0, ("gold", "silver"))
    asyncio.run(engine.tick(1621.0))
    # Both assets are now over their cap, so neither fires again.
    assert len(engine.telegram.messages) == 2


def test_a_closed_alert_frees_the_exposure(config, tmp_path, monkeypatch):
    """Only the open alerts count towards the exposure."""
    _only(config, assets=("gold",), setups=("dip", "momentum"))
    _evaluators(monkeypatch, {"dip": 10, "momentum": 10})
    config.raw["risk"]["max_open_exposure_cents"] = 15
    engine = _engine(config, tmp_path)
    asyncio.run(engine.tick(1500.0))
    assert len(engine.telegram.messages) == 1
    engine._active.clear()          # the position was closed
    _refresh(engine, 1621.0, ("gold",))
    asyncio.run(engine.tick(1621.0))
    assert len(engine.telegram.messages) == 2


def test_an_alert_that_hit_its_take_profit_is_a_closed_position(config, tmp_path, monkeypatch):
    """
    A take profit closes the position - it must not hold the contract and
    it must not count towards the open exposure.

    The journal books a take profit as ``tp`` right away and a restart does
    not adopt it again, so the guards have to see it as closed too.
    """
    _only(config, assets=("gold",), setups=("dip", "momentum"))
    _evaluators(monkeypatch, {"dip": 10, "momentum": 10})
    config.raw["risk"]["one_setup_per_contract"] = True
    config.raw["risk"]["max_open_exposure_cents"] = 15
    engine = _engine(config, tmp_path)
    asyncio.run(engine.tick(1500.0))
    assert len(engine.telegram.messages) == 1
    # The dip alert hit its take profit: the journal calls it closed.
    for alert in engine._active.values():
        alert.tp_hit = True
    _refresh(engine, 1621.0, ("gold",))
    asyncio.run(engine.tick(1621.0))
    assert len(engine.telegram.messages) == 2
