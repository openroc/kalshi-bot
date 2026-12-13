"""Tests for the "why did it not alert?" watch summary in the log."""

from __future__ import annotations

import asyncio
import logging

from conftest import series_from

from k15m.config import Config
from k15m.engine import Engine
from k15m.logbook import Logbook
from k15m.settings_store import SettingsStore


def _engine(tmp_path, config, settings, contract, series):
    return Engine(
        config=config,
        settings=settings,
        telegram=None,
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": contract} if contract is not None else {},
        series={"gold": series} if series is not None else {},
    )


def _quiet_contract():
    """A contract where no setup can fire: YES ask 50c, flat price."""
    from k15m.kalshi import Contract

    return Contract(
        ticker="KXGOLD15M-26DEC091200-15",
        event_ticker="KXGOLD15M-26DEC091200",
        series_ticker="KXGOLD15M",
        target_price=2651.0,
        open_time=1000.0,
        close_time=1900.0,
        yes_bid=48,
        yes_ask=50,
        no_bid=50,
        no_ask=52,
        volume=500,
    )


def _flat_series(now):
    return series_from([(now - 120, 2650.0), (now - 30, 2650.0), (now, 2650.0)])


def test_watch_line_explains_every_setup(tmp_path, config):
    settings = SettingsStore(tmp_path / "settings.json")
    now = 1500.0
    engine = _engine(tmp_path, config, settings, _quiet_contract(), _flat_series(now))

    asyncio.run(engine.tick(now))
    line = engine._watch_line("gold", now)

    assert "watching KXGOLD15M-26DEC091200-15" in line
    assert "price 2650.000 (target 2651.000)" in line
    assert "YES 50c / NO 52c" in line
    assert "6.7 min left" in line
    assert "no alert:" in line
    # Every enabled setup explains itself.
    assert "dip: YES ask 50c > 15c" in line
    assert "momentum: underlying moved" in line
    # The fade is switched off in the shipped config, so it is not evaluated
    # and has nothing to explain.
    assert "fade:" not in line


def test_watch_line_without_contract(tmp_path, config):
    settings = SettingsStore(tmp_path / "settings.json")
    engine = _engine(tmp_path, config, settings, None, None)
    line = engine._watch_line("gold", 1500.0)
    assert line == "[gold] no contract discovered yet"


def test_summary_is_logged_on_the_interval(tmp_path, config, caplog):
    settings = SettingsStore(tmp_path / "settings.json")
    now = 1500.0
    engine = _engine(tmp_path, config, settings, _quiet_contract(), _flat_series(now))

    with caplog.at_level(logging.INFO, logger="k15m.engine"):
        asyncio.run(engine.tick(now))
        first = [r for r in caplog.records if "no alert:" in r.getMessage()]
        assert len(first) == 1

        # A second tick inside the interval stays quiet.
        asyncio.run(engine.tick(now + 1))
        assert len([r for r in caplog.records if "no alert:" in r.getMessage()]) == 1

        # After the interval the summary is printed again.
        asyncio.run(engine.tick(now + 61))
        assert len([r for r in caplog.records if "no alert:" in r.getMessage()]) == 2


def test_summary_can_be_switched_off(tmp_path, config, caplog):
    settings = SettingsStore(tmp_path / "settings.json")
    config.raw["logging"]["watch_summary_s"] = 0
    now = 1500.0
    engine = _engine(tmp_path, config, settings, _quiet_contract(), _flat_series(now))

    with caplog.at_level(logging.INFO, logger="k15m.engine"):
        asyncio.run(engine.tick(now))
        asyncio.run(engine.tick(now + 600))
    assert not [r for r in caplog.records if "no alert:" in r.getMessage()]
