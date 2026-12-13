"""
Tests for the health/diagnostics behaviour.

The bot must always say WHY it is silent:

* a dead price feed has to name the cause (e.g. a missing PYTH_API_KEY),
* a dead market feed (no contract data) has to be reported as well,
* an optional missing API key must not produce a warning every 30 seconds,
* a blocked Kalshi connection must not disappear into the debug log.
"""

from __future__ import annotations

import asyncio
import logging

from conftest import series_from

from k15m.engine import Engine
from k15m.kalshi import Contract, KalshiClient, KalshiStream, MarketBook
from k15m.logbook import Logbook
from k15m.settings_store import SettingsStore


class FakeTelegram:
    def __init__(self) -> None:
        self.messages = []

    async def send(self, text: str, chat_id=None) -> bool:
        self.messages.append(text)
        return True


class FakeFeed:
    """A Pyth feed stub that can report *why* it has no data."""

    def __init__(self, age=None, last_error=None, connected=True):
        self.age = age
        self.last_error = last_error
        self.connected = connected

    def stale_seconds(self, now=None):
        return self.age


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


# ------------------------------------------------------------------ health
def test_health_message_names_the_missing_pyth_key(tmp_path, config):
    """"no price data" is useless unless it says WHY."""
    engine, tg = _engine(tmp_path, config)
    engine.feeds = {
        "gold": FakeFeed(age=None, last_error="no PYTH_API_KEY configured (free key at https://app.pyth.com)"),
    }

    asyncio.run(engine.check_health(2_000.0))

    assert tg.messages, "a dead price feed must produce a health message"
    assert any("no PYTH_API_KEY configured" in m for m in tg.messages)


def test_health_reports_a_dead_kalshi_feed(tmp_path, config):
    """No contract data = no alerts, so it has to be reported as well."""
    engine, tg = _engine(tmp_path, config)
    engine.contracts.pop("gold")
    engine.kalshi_attached = True
    engine.kalshi_error = "connection timed out"

    asyncio.run(engine.check_health(2_000.0))
    assert not any("Kalshi" in m for m in tg.messages), "no message during the grace period"

    asyncio.run(engine.check_health(2_000.0 + 61))
    assert any("no contract data from Kalshi" in m and "connection timed out" in m for m in tg.messages)


def test_no_kalshi_health_message_without_a_live_client(tmp_path, config):
    """Replay mode has no Kalshi client, so it must stay quiet."""
    engine, tg = _engine(tmp_path, config)
    engine.contracts.pop("gold")

    asyncio.run(engine.check_health(2_000.0 + 600))
    assert not any("Kalshi" in m for m in tg.messages)


def test_stale_feed_does_not_health_alert_every_tick(tmp_path, config):
    """
    The stale message contains the age, which grows every second.  If the
    de-duplication compared the text, the bot would send one health alert
    per second for the whole outage.
    """
    engine, tg = _engine(tmp_path, config)
    engine.feeds = {"gold": FakeFeed(age=13_465)}

    for offset in range(5):
        engine.feeds["gold"].age = 13_465 + offset
        asyncio.run(engine.check_health(2_000.0 + offset))

    stale = [m for m in tg.messages if "no price update" in m]
    assert len(stale) == 1, f"expected one health message, got {len(stale)}"


def test_health_alert_is_repeated_after_the_repeat_window(tmp_path, config):
    """A long outage must be re-announced, but only after the window."""
    config.raw.setdefault("health", {})["re_notify_s"] = 600
    engine, tg = _engine(tmp_path, config)
    engine.feeds = {"gold": FakeFeed(age=13_465)}

    asyncio.run(engine.check_health(2_000.0))
    asyncio.run(engine.check_health(2_000.0 + 599))
    assert len([m for m in tg.messages if "no price update" in m]) == 1

    asyncio.run(engine.check_health(2_000.0 + 601))
    assert len([m for m in tg.messages if "no price update" in m]) == 2


def test_the_repeat_window_is_configurable(tmp_path, config):
    """
    A feed that is dead for days must not write a message every ten minutes.

    The shipped config uses six hours; the test pins a short window so it
    does not depend on the shipped value.
    """
    config.raw.setdefault("health", {})["re_notify_s"] = 3600
    engine, tg = _engine(tmp_path, config)
    engine.feeds = {"gold": FakeFeed(age=13_465)}

    asyncio.run(engine.check_health(2_000.0))
    asyncio.run(engine.check_health(2_000.0 + 3_599))
    assert len([m for m in tg.messages if "no price update" in m]) == 1

    asyncio.run(engine.check_health(2_000.0 + 3_601))
    assert len([m for m in tg.messages if "no price update" in m]) == 2


def test_zero_repeat_window_says_it_once_per_outage(tmp_path, config):
    """``re_notify_s: 0`` means one message per outage, nothing more."""
    config.raw.setdefault("health", {})["re_notify_s"] = 0
    engine, tg = _engine(tmp_path, config)
    engine.feeds = {"gold": FakeFeed(age=13_465)}

    for offset in range(5):
        engine.feeds["gold"].age = 13_465 + offset
        asyncio.run(engine.check_health(2_000.0 + offset))
    assert len([m for m in tg.messages if "no price update" in m]) == 1

    # A day later - still the same problem, still quiet.
    asyncio.run(engine.check_health(2_000.0 + 86_400))
    assert len([m for m in tg.messages if "no price update" in m]) == 1

    # The feed recovers and dies again: a new outage is announced.
    engine.feeds["gold"].age = None
    asyncio.run(engine.check_health(2_000.0 + 86_401))
    engine.feeds["gold"].age = 13_465
    asyncio.run(engine.check_health(2_000.0 + 86_402))
    assert len([m for m in tg.messages if "no price update" in m]) == 2


def test_a_repeated_health_alert_says_it_is_still_down(tmp_path, config):
    """The user has to be able to tell a repeat from a new incident."""
    config.raw.setdefault("health", {})["re_notify_s"] = 600
    engine, tg = _engine(tmp_path, config)
    engine.feeds = {"gold": FakeFeed(age=13_465)}

    asyncio.run(engine.check_health(2_000.0))
    asyncio.run(engine.check_health(2_000.0 + 601))

    stale = [m for m in tg.messages if "no price update" in m]
    assert len(stale) == 2
    assert "still down" not in stale[0]
    assert "still down" in stale[1]


def test_the_shipped_config_uses_a_quiet_health_window(config):
    """The shipped config must not repeat a dead feed every ten minutes."""
    health = config.get("health", {}) or {}
    assert int(health.get("re_notify_s", 600)) >= 3600


# ------------------------------------------------------------------ kalshi
class _BoomSession:
    """A session whose GET always fails (simulates a blocked network)."""

    def get(self, url, params=None, headers=None, timeout=None, proxy=None, **kwargs):
        class _Ctx:
            async def __aenter__(self):
                raise OSError("connection timed out")

            async def __aexit__(self, *args):
                return False

        return _Ctx()


def test_kalshi_client_records_the_transport_error():
    """A dead network must be visible, not swallowed into a debug line."""
    client = KalshiClient({}, session=_BoomSession())  # type: ignore[arg-type]
    payload = asyncio.run(client._get("/markets", {"series_ticker": "KXGOLD15M"}))

    assert payload == {}
    assert client.last_error and "timed out" in client.last_error


def test_websocket_without_a_key_warns_once(caplog):
    """The key is optional; the bot must not nag about it every 30 seconds."""
    client = KalshiClient({}, session=None)  # type: ignore[arg-type]
    client.signer = None
    client.bearer = None
    stream = KalshiStream(client, MarketBook())

    with caplog.at_level(logging.WARNING):
        asyncio.run(stream._run())

    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "API key" in warnings[0]
