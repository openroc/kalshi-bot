"""
Tests for the startup behaviour of the price feed.

After a restart the price history file still holds the ticks of the
previous run.  If those ticks count as "the current price", the bot
reports a dead feed ("no price update for 359s") a second after it
starts and stays silent about the fact that the websocket has not even
connected yet.
"""

from __future__ import annotations

import asyncio

from conftest import series_from

from k15m.engine import Engine
from k15m.kalshi import Contract
from k15m.logbook import Logbook
from k15m.pyth import FeedMeta, PythFeed
from k15m.settings_store import SettingsStore


class FakeTelegram:
    def __init__(self) -> None:
        self.messages = []

    async def send(self, text: str, chat_id=None) -> bool:
        self.messages.append(text)
        return True


class FakeFeed:
    """A Pyth feed stub that can report *why* it has no data."""

    def __init__(self, age=None, last_error=None, connected=True, uptime=0.0):
        self.age = age
        self.last_error = last_error
        self.connected = connected
        self._uptime = uptime

    def stale_seconds(self, now=None):
        return self.age

    def uptime_seconds(self, now=None):
        return self._uptime


def _contract() -> Contract:
    return Contract(
        ticker="KXGOLD15M-26DEC091200-15",
        event_ticker="KXGOLD15M-26DEC091200",
        series_ticker="KXGOLD15M",
        target_price=2651.0,
        open_time=1_000.0,
        close_time=1_900.0,
        yes_bid=8,
        yes_ask=10,
        no_bid=90,
        no_ask=92,
        volume=500,
    )


def _engine(tmp_path, config):
    tg = FakeTelegram()
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=tg,
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": _contract()},
        series={"gold": series_from([(1_000.0, 2650.0)])},
    )
    return engine, tg


# --------------------------------------------------------------- the feed
def test_history_ticks_do_not_count_as_live_data():
    """A restart must not look like a feed that died minutes ago."""
    feed = PythFeed(asset="gold", pyth_cfg={}, api_key="dummy")
    feed.started_at = 1_000.0
    # Old tick restored from the history file.
    feed.series.add(600.0, 2650.0)

    assert feed.stale_seconds(now=1_010.0) is None, "history is not live data"
    assert feed.uptime_seconds(now=1_010.0) == 10.0


def test_a_live_tick_makes_the_feed_fresh():
    feed = PythFeed(asset="gold", pyth_cfg={}, api_key="dummy")
    feed.started_at = 1_000.0
    feed._apply(2650.0, 1_005.0)

    assert feed.stale_seconds(now=1_010.0) == 5.0
    assert feed.is_stale(now=1_010.0) is False
    assert feed.is_stale(now=1_500.0) is True


def test_a_live_tick_clears_an_old_history_tick():
    feed = PythFeed(asset="gold", pyth_cfg={}, api_key="dummy")
    feed.series.add(600.0, 2650.0)
    feed._apply(2651.0, 1_005.0)

    assert feed.stale_seconds(now=1_006.0) == 1.0


# --------------------------------------------------------------- the engine
def test_no_health_message_during_the_startup_grace(tmp_path, config):
    """Right after a restart the bot must not cry "dead feed"."""
    engine, tg = _engine(tmp_path, config)
    engine.feeds = {"gold": FakeFeed(age=None, last_error=None, uptime=5.0)}

    asyncio.run(engine.check_health(2_000.0))

    assert not tg.messages, "the feed is still starting - stay quiet"


def test_health_message_after_the_grace_expires(tmp_path, config):
    """If nothing arrives at all, the bot must say so."""
    engine, tg = _engine(tmp_path, config)
    engine.feeds = {"gold": FakeFeed(age=None, last_error=None, uptime=90.0)}

    asyncio.run(engine.check_health(2_000.0))

    assert any("no price data received yet" in m for m in tg.messages)


def test_a_hard_error_is_reported_immediately(tmp_path, config):
    """A missing key or a denied entitlement does not fix itself."""
    engine, tg = _engine(tmp_path, config)
    engine.feeds = {
        "gold": FakeFeed(age=None, last_error="Not entitled: feed 3153", uptime=3.0),
    }

    asyncio.run(engine.check_health(2_000.0))

    assert any("Not entitled: feed 3153" in m for m in tg.messages)


def test_a_transient_error_keeps_the_startup_grace(tmp_path, config):
    """
    A rate limited websocket is not a broken feed.

    When several feeds connect at the same time the Pyth endpoint
    answers 429 and the feed is back a few seconds later.  That must
    not produce a health alert about a feed that is already working.
    """
    engine, tg = _engine(tmp_path, config)
    engine.feeds = {
        "gold": FakeFeed(
            age=None,
            last_error="server rejected WebSocket connection: HTTP 429",
            uptime=5.0,
        ),
    }

    asyncio.run(engine.check_health(2_000.0))

    assert not tg.messages, "a transient transport error must not raise a health alert"


def test_a_transient_error_is_reported_after_the_grace(tmp_path, config):
    """When the grace period is over the reason has to be visible."""
    engine, tg = _engine(tmp_path, config)
    engine.feeds = {
        "gold": FakeFeed(
            age=None,
            last_error="server rejected WebSocket connection: HTTP 429",
            uptime=90.0,
        ),
    }

    asyncio.run(engine.check_health(2_000.0))

    assert any("HTTP 429" in m for m in tg.messages)


def test_a_missing_api_key_is_reported_immediately(tmp_path, config):
    """No key at all is a permanent problem, not a hiccup."""
    engine, tg = _engine(tmp_path, config)
    engine.feeds = {
        "gold": FakeFeed(
            age=None,
            last_error="no PYTH_API_KEY configured (free key at https://app.pyth.com)",
            uptime=3.0,
        ),
    }

    asyncio.run(engine.check_health(2_000.0))

    assert any("PYTH_API_KEY" in m for m in tg.messages)


def test_a_stale_live_price_is_reported(tmp_path, config):
    """A feed that stops streaming is still a problem."""
    engine, tg = _engine(tmp_path, config)
    engine.feeds = {"gold": FakeFeed(age=359.0, last_error=None, uptime=600.0)}

    asyncio.run(engine.check_health(2_000.0))

    assert any("no price update for 359s" in m for m in tg.messages)
