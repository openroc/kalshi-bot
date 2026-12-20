"""
How fresh the prices have to be before the bot may alert.

The alternative price sources push a heartbeat about once a second, so a
quiet market is not a dead feed any more.  That changes two things:

  * the feed gate looks at the last sign of life (the heartbeat), not at
    the age of the last trade - a pair that did not trade for two minutes
    must not pause the alerts,
  * a setup that measures a move over a window waits for a tick inside
    that window - a window measured between two old ticks is a move that
    ended long before the window did.

A replay (no feed at all) keeps the old behaviour: there the age of the
last price is the age of the feed.
"""

from __future__ import annotations

import asyncio

from conftest import series_from

from k15m.alt import AltFeed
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


def _dip_setup(config) -> None:
    for name in ("gold", "silver"):
        cfg = config.setup_cfg(name, "dip")
        cfg.update(DIP)
        config.raw["assets"][name]["setups"]["dip"] = cfg


def _engine(tmp_path, config, settings, contract, series, feeds=None):
    return Engine(
        config=config,
        settings=settings,
        telegram=FakeTelegram(),
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": contract},
        series={"gold": series},
        feeds=feeds or {},
    )


def _alt_feed(asset: str = "gold") -> AltFeed:
    return AltFeed(asset=asset, kind="kraken_ws", cfg={}, stale_after_s=90.0)


def test_a_quiet_market_does_not_pause_the_asset(tmp_path, config, contract):
    """
    The socket is alive, the pair simply did not trade.

    The asset must not be paused for a stale feed - that is exactly what
    used to stop the alerts of BNB, DOGE and HYPE.
    """
    settings = SettingsStore(tmp_path / "settings.json")
    _dip_setup(config)
    now = 1500.0
    feed = _alt_feed()
    feed.apply(2645.0, now - 120.0)   # the last trade was two minutes ago
    feed.touch(now)                   # the heartbeat says the socket is fine
    engine = _engine(tmp_path, config, settings, contract, feed.series, {"gold": feed})

    asyncio.run(engine.tick(now))
    note = engine._watch_notes.get("gold") or ""
    assert "stale" not in note, note


def test_a_quiet_market_makes_the_setup_wait_for_a_tick(tmp_path, config, contract):
    """A window measured between two old ticks is not a signal."""
    settings = SettingsStore(tmp_path / "settings.json")
    _dip_setup(config)
    now = 1500.0
    feed = _alt_feed()
    feed.apply(2645.0, now - 120.0)
    feed.touch(now)
    engine = _engine(tmp_path, config, settings, contract, feed.series, {"gold": feed})

    fired = asyncio.run(engine.tick(now))
    assert fired == []
    assert "no price update" in engine._watch_reasons["gold"]["dip"]


def test_a_tick_inside_the_window_alerts_as_usual(tmp_path, config, contract):
    """The new gate must not silence the setups that do have a fresh tick."""
    settings = SettingsStore(tmp_path / "settings.json")
    _dip_setup(config)
    now = 1500.0
    feed = _alt_feed()
    feed.apply(2640.0, now - 120.0)
    feed.apply(2645.0, now - 30.0)
    feed.apply(2650.0, now - 1.0)
    feed.touch(now)
    engine = _engine(tmp_path, config, settings, contract, feed.series, {"gold": feed})

    fired = asyncio.run(engine.tick(now))
    assert len(fired) == 1


def test_a_dead_feed_still_pauses_the_asset(tmp_path, config, contract):
    """No heartbeat and no price: that is a dead feed and it pauses."""
    settings = SettingsStore(tmp_path / "settings.json")
    _dip_setup(config)
    now = 1500.0
    feed = _alt_feed()
    feed.apply(2645.0, now - 200.0)   # no heartbeat ever arrived
    engine = _engine(tmp_path, config, settings, contract, feed.series, {"gold": feed})

    asyncio.run(engine.tick(now))
    note = engine._watch_notes.get("gold") or ""
    assert "price feed stale" in note, note


def test_without_a_feed_the_price_age_decides(tmp_path, config, contract):
    """A replay has no feed: the age of the last price is the age of the feed."""
    settings = SettingsStore(tmp_path / "settings.json")
    _dip_setup(config)
    now = 1500.0
    series = series_from([(now - 200, 2645.0)])
    engine = _engine(tmp_path, config, settings, contract, series, {})

    asyncio.run(engine.tick(now))
    note = engine._watch_notes.get("gold") or ""
    assert "price feed stale" in note, note


def test_without_a_feed_a_fresh_price_still_alerts(tmp_path, config, contract):
    """The replay path keeps its old behaviour - a fresh price alerts."""
    settings = SettingsStore(tmp_path / "settings.json")
    _dip_setup(config)
    now = 1500.0
    series = series_from([(now - 120, 2640.0), (now - 30, 2645.0), (now - 1, 2650.0)])
    engine = _engine(tmp_path, config, settings, contract, series, {})

    fired = asyncio.run(engine.tick(now))
    assert len(fired) == 1
