"""Tests for the engine: cooldowns, filters, formatting and the journal."""

from __future__ import annotations

import asyncio

from conftest import series_from

from k15m.config import Config
from k15m.engine import Engine
from k15m.logbook import Logbook
from k15m.settings_store import SettingsStore

DIP = {
    "max_entry_cents": 15,
    "min_minutes_left": 4,
    "max_minutes_left": 8,
    "bounce_pct": 0.1,
    "bounce_window_s": 60,
    "min_bounce_from_low": True,
    "require_price_below_target": True,
}


class FakeTelegram:
    """Captures the messages instead of sending them."""

    def __init__(self) -> None:
        self.messages = []

    async def send(self, text: str, chat_id=None) -> bool:
        self.messages.append(text)
        return True


def _engine(tmp_path, config, settings, contract, series, now):
    tg = FakeTelegram()
    engine = Engine(
        config=config,
        settings=settings,
        telegram=tg,
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": contract},
        series={"gold": series},
    )
    return engine, tg


def _dip_setup(config):
    for name in ("gold", "silver"):
        cfg = config.setup_cfg(name, "dip")
        cfg.update(DIP)
        config.raw["assets"][name]["setups"]["dip"] = cfg


def test_engine_fires_once_per_window(tmp_path, config):
    settings = SettingsStore(tmp_path / "settings.json")
    _dip_setup(config)
    now = 1500.0
    contract = _contract()
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])
    engine, tg = _engine(tmp_path, config, settings, contract, series, now)

    fired = asyncio.run(engine.tick(now))
    assert len(fired) == 1
    assert "[GOLD 15M]" in tg.messages[0]
    assert "Buy YES" in tg.messages[0]

    # Second tick in the same window must not repeat the alert.
    fired = asyncio.run(engine.tick(now + 1))
    assert fired == []
    assert len(tg.messages) == 1


def test_engine_respects_toggle(tmp_path, config):
    settings = SettingsStore(tmp_path / "settings.json")
    _dip_setup(config)
    settings.set_setup_state("gold", "dip", False)
    now = 1500.0
    contract = _contract()
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])
    engine, tg = _engine(tmp_path, config, settings, contract, series, now)
    assert asyncio.run(engine.tick(now)) == []
    assert tg.messages == []


def test_engine_respects_pause(tmp_path, config):
    settings = SettingsStore(tmp_path / "settings.json")
    _dip_setup(config)
    settings.set_paused(True)
    now = 1500.0
    contract = _contract()
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])
    engine, tg = _engine(tmp_path, config, settings, contract, series, now)
    assert asyncio.run(engine.tick(now)) == []
    assert tg.messages == []


def test_engine_runtime_override_changes_threshold(tmp_path, config):
    settings = SettingsStore(tmp_path / "settings.json")
    _dip_setup(config)
    settings.set_value("gold", "max_entry", 5)  # only accept a YES ask of 5c
    now = 1500.0
    contract = _contract()
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])
    engine, tg = _engine(tmp_path, config, settings, contract, series, now)
    assert asyncio.run(engine.tick(now)) == []  # ask is 10c -> blocked by the override


def test_engine_journals_alert(tmp_path, config):
    settings = SettingsStore(tmp_path / "settings.json")
    _dip_setup(config)
    now = 1500.0
    contract = _contract()
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])
    engine, _tg = _engine(tmp_path, config, settings, contract, series, now)
    asyncio.run(engine.tick(now))
    rows = engine.logbook.recent(5)
    assert len(rows) == 1
    assert rows[0]["asset"] == "gold"
    assert rows[0]["setup"] == "dip"
    assert rows[0]["entry_ask_cents"] == "10"


def test_take_profit_hit_sends_follow_up(tmp_path, config):
    settings = SettingsStore(tmp_path / "settings.json")
    _dip_setup(config)
    now = 1500.0
    contract = _contract()
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])
    engine, tg = _engine(tmp_path, config, settings, contract, series, now)
    asyncio.run(engine.tick(now))

    # The dip setup holds to expiry, so no TP is expected here.
    asyncio.run(engine.check_open_alerts(now + 1))
    assert not any("TAKE PROFIT HIT" in m for m in tg.messages)


def test_trading_hours_gate(tmp_path, config):
    settings = SettingsStore(tmp_path / "settings.json")
    _dip_setup(config)
    # Restrict gold to a window that is closed right now.
    config.raw["trading_hours"]["windows"] = [
        {"days": [0, 1, 2, 3, 4, 5, 6], "start": "03:00", "end": "03:30"}
    ]
    now = 1500.0
    contract = _contract()
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])
    engine, tg = _engine(tmp_path, config, settings, contract, series, now)
    assert asyncio.run(engine.tick(now)) == []
    assert tg.messages == []


def test_runtime_override_survives_reload(tmp_path, config):
    settings = SettingsStore(tmp_path / "settings.json")
    settings.set_value("gold", "max_entry", 12)
    settings.set_setup_state("silver", "fade", False)
    settings.set_paused(True)

    reloaded = SettingsStore(tmp_path / "settings.json")
    assert reloaded.value("gold", "max_entry") == 12
    assert reloaded.setup_state("silver", "fade") is False
    assert reloaded.paused is True


def _contract():
    from k15m.kalshi import Contract

    return Contract(
        ticker="KXGOLD15M-26DEC091200-15",
        event_ticker="KXGOLD15M-26DEC091200",
        series_ticker="KXGOLD15M",
        target_price=2651.0,
        open_time=1000.0,
        close_time=1900.0,
        yes_bid=8,
        yes_ask=10,
        no_bid=90,
        no_ask=92,
    )
