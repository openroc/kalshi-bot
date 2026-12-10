"""
Regression tests for the fixes of the deep code review.

Each test pins down one behaviour that was broken before the review:

* a stale Pyth feed must not produce alerts (the health message promises it)
* the news calendar "flag" mode must tag the alert, "pause" must suppress it
* risk.min_contract_volume must actually be enforced
* Telegram must stay silent for unauthorised chats and reach every allowed one
* the Pyth Lazer feed id must match as text (int vs string)
* pct_change must never look into the future
* the Kalshi websocket must follow the contract rollover
* the price history file must stay bounded
"""

from __future__ import annotations

import asyncio

from conftest import series_from

from k15m.config import Config
from k15m.engine import Engine
from k15m.indicators import PriceSeries
from k15m.kalshi import Contract, KalshiStream, MarketBook
from k15m.logbook import Logbook
from k15m.pyth import FeedMeta, PythFeed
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
    def __init__(self) -> None:
        self.messages = []

    async def send(self, text: str, chat_id=None) -> bool:
        self.messages.append(text)
        return True


class FakeCalendar:
    """A calendar that always reports one high-impact event nearby."""

    def __init__(self) -> None:
        self.events = [type("Ev", (), {"title": "FOMC Statement"})()]

    def active_events(self, now=None):
        return self.events


def _dip_setup(config):
    for name in ("gold", "silver"):
        cfg = config.setup_cfg(name, "dip")
        cfg.update(DIP)
        config.raw["assets"][name]["setups"]["dip"] = cfg


def _contract(volume: int = 500) -> Contract:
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
        volume=volume,
    )


def _engine(tmp_path, config, contract, series, macro=None):
    tg = FakeTelegram()
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=tg,
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": contract},
        series={"gold": series},
        macro=macro or {},
    )
    return engine, tg


# ---------------------------------------------------------------- staleness
def test_stale_price_blocks_alert(tmp_path, config):
    """A dead feed must not trigger an alert on an old price."""
    _dip_setup(config)
    now = 1500.0
    contract = _contract()
    # The newest tick is 5 minutes old -> the feed is stale (limit 90s).
    series = series_from([(now - 300, 2645.0), (now - 240, 2646.0), (now - 300, 2650.0)])
    engine, tg = _engine(tmp_path, config, contract, series)

    assert asyncio.run(engine.tick(now)) == []
    assert tg.messages == []


def test_fresh_price_fires(tmp_path, config):
    """The counterpart: a fresh tick still fires."""
    _dip_setup(config)
    now = 1500.0
    contract = _contract()
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])
    engine, tg = _engine(tmp_path, config, contract, series)

    assert len(asyncio.run(engine.tick(now))) == 1
    assert len(tg.messages) == 1


# --------------------------------------------------------------------- news
def test_news_flag_mode_tags_the_alert(tmp_path, config):
    """'flag' mode sends the alert and marks it with a NEWS tag."""
    _dip_setup(config)
    config.raw["news_calendar"] = {"enabled": True, "mode": "flag"}
    now = 1500.0
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])
    engine, tg = _engine(tmp_path, config, _contract(), series, macro={"calendar": FakeCalendar()})

    assert len(asyncio.run(engine.tick(now))) == 1
    assert "NEWS" in tg.messages[0]
    assert "FOMC Statement" in tg.messages[0]


def test_news_pause_mode_suppresses_the_alert(tmp_path, config):
    _dip_setup(config)
    config.raw["news_calendar"] = {"enabled": True, "mode": "pause"}
    now = 1500.0
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])
    engine, tg = _engine(tmp_path, config, _contract(), series, macro={"calendar": FakeCalendar()})

    assert asyncio.run(engine.tick(now)) == []
    assert tg.messages == []


# ------------------------------------------------------------------ volume
def test_min_contract_volume_is_enforced(tmp_path, config):
    """risk.min_contract_volume is a real gate, not a dead config key."""
    _dip_setup(config)
    config.raw["risk"]["min_contract_volume"] = 1000
    now = 1500.0
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])

    engine, tg = _engine(tmp_path, config, _contract(volume=500), series)
    assert asyncio.run(engine.tick(now)) == []
    assert tg.messages == []

    engine2, tg2 = _engine(tmp_path, config, _contract(volume=1500), series)
    assert len(asyncio.run(engine2.tick(now))) == 1
    assert len(tg2.messages) == 1


# ---------------------------------------------------------------- telegram
def test_telegram_ignores_unauthorised_chat():
    from k15m.telegram import TelegramClient

    client = TelegramClient(token="tok", chat_ids={111})
    sent = []

    async def fake_send(text, chat_id=None, retries=3):
        sent.append((text, chat_id))
        return True

    client.send = fake_send  # type: ignore[assignment]
    called = []

    async def handler(args, ctx):
        called.append(args)

    update = {
        "update_id": 1,
        "message": {"chat": {"id": 999}, "text": "/status"},
    }
    asyncio.run(client._handle_update(update, handler))
    assert called == []
    assert sent == []


def test_telegram_sends_to_every_allowed_chat():
    from k15m.telegram import TelegramClient

    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        async def json(self, content_type=None):
            return self._payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        def __init__(self):
            self.posts = []

        def post(self, url, json=None, timeout=None):
            self.posts.append(json)
            return FakeResponse({"ok": True})

    session = FakeSession()
    client = TelegramClient(token="tok", chat_ids={111, 222}, session=session)  # type: ignore[arg-type]
    assert asyncio.run(client.send("hello")) is True
    assert [p["chat_id"] for p in session.posts] == [111, 222]


# -------------------------------------------------------------------- pyth
def test_lazer_feed_id_matches_as_text():
    """The catalogue stores 3153 (int), the stream may send '3153' (str)."""
    feed = PythFeed(asset="gold", pyth_cfg={})
    feed.meta = FeedMeta(
        symbol="METAL.INDEX.GOLD/USD",
        hermes_id="abc",
        lazer_id=3153,
        exponent=-5,
        min_channel="fixed_rate@200ms",
    )
    message = {
        "parsed": {
            "timestampUs": 1_700_000_000_000_000,
            "priceFeeds": [
                {
                    "priceFeedId": "3153",  # string, not int
                    "price": {"value": 265000000, "exponent": -5},
                    "feedUpdateTimestamp": 1_700_000_000_000_000,
                }
            ],
        }
    }
    feed._handle_ws(__import__("json").dumps(message))
    assert feed.series.last_price() == 2650.0


def test_price_history_file_is_trimmed(tmp_path):
    """The history file must not grow without bound."""
    import time

    history = tmp_path / "price_gold.csv"
    old = time.time() - 86_400.0     # far outside the age window
    recent = time.time() - 5.0       # inside the age window
    with history.open("w", encoding="utf-8") as fh:
        for i in range(50):
            fh.write(f"{old + i},{2650 + i}\n")
        for i in range(50):
            fh.write(f"{recent + i},{2650 + i}\n")

    feed = PythFeed(
        asset="gold",
        pyth_cfg={},
        history_file=str(history),
        history_max_rows=1000,
        history_max_age_s=60,
    )
    feed.load_history()
    # Only the rows inside the age window are kept...
    assert len(feed.series) == 50
    # ...and the file on disk was rewritten, not left with the old rows.
    lines = [line for line in history.read_text(encoding="utf-8").splitlines() if line]
    assert len(lines) == 50


# -------------------------------------------------------------- indicators
def test_pct_change_does_not_look_into_the_future():
    import pytest

    series = PriceSeries()
    series.add(100.0, 2640.0)
    series.add(200.0, 2645.0)
    series.add(300.0, 2650.0)
    # At t=200 the price is 2645 - the tick at t=300 must not be used yet.
    assert series.pct_change(100.0, 200.0) == pytest.approx((2645.0 - 2640.0) / 2640.0 * 100.0)


def test_min_since_respects_the_upper_bound():
    series = PriceSeries()
    series.add(100.0, 2645.0)
    series.add(150.0, 2600.0)
    series.add(200.0, 2700.0)
    assert series.min_since(0.0, 120.0) == 2645.0


# ------------------------------------------------------------------ kalshi
def test_websocket_subscription_follows_the_rollover():
    """After a rollover the websocket must subscribe to the new contract."""

    class FakeWs:
        def __init__(self):
            self.sent = []

        async def send(self, payload):
            self.sent.append(payload)

    from k15m.kalshi import KalshiClient

    client = KalshiClient({}, session=None)  # type: ignore[arg-type]
    stream = KalshiStream(client, MarketBook())
    ws = FakeWs()

    stream.set_subscriptions({"KXGOLD15M-OLD"})
    asyncio.run(stream._send_subscribe(ws))
    assert stream._sent_tickers == {"KXGOLD15M-OLD"}

    # The contract rolls over -> the subscription set changes.
    stream.set_subscriptions({"KXGOLD15M-NEW"})
    assert stream._subscribed != stream._sent_tickers

    asyncio.run(stream._send_subscribe(ws))
    assert stream._sent_tickers == {"KXGOLD15M-NEW"}
    assert "KXGOLD15M-NEW" in ws.sent[-1]
