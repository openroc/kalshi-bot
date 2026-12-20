"""
The alternative price source (k15m/alt.py).

The tests are about the parts that can be checked without a network: the
parsing of the websocket messages, the configuration wiring, the freshness
rules and the provenance of a recorded tick.  The live connection is
verified by the deployment, not here.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from k15m.alt import (
    AltFeed,
    CoinbaseSource,
    KrakenSource,
    build_alt_feeds,
    describe_sources,
    extract_path,
    parse_coinbase_ticker,
    parse_kraken_ticker,
    parse_timestamp,
    resolve_proxy,
)


# --------------------------------------------------------------- parsing
def test_kraken_ticker_reads_the_price_of_a_known_symbol():
    message = {
        "channel": "ticker",
        "type": "update",
        "data": [{"symbol": "BTC/USD", "last": 47000.5, "bid": 47000.0}],
    }
    asset, price, _ts = parse_kraken_ticker(message, {"BTC/USD": "btc"})[0]
    assert (asset, price) == ("btc", 47000.5)


def test_kraken_ticker_uses_the_timestamp_of_the_entry():
    """The time belongs to the entry, not to the message around it."""
    message = {
        "channel": "ticker",
        "type": "update",
        "data": [{"symbol": "BTC/USD", "last": 47000.5, "timestamp": "2026-12-20T00:21:06.065178Z"}],
    }
    _asset, _price, ts = parse_kraken_ticker(message, {"BTC/USD": "btc"})[0]
    assert ts == pytest.approx(1797726066.065178, abs=1e-3)


def test_kraken_ticker_ignores_symbols_we_do_not_track():
    message = {
        "channel": "ticker",
        "type": "update",
        "data": [{"symbol": "EUR/USD", "last": 1.2}],
    }
    assert parse_kraken_ticker(message, {"BTC/USD": "btc"}) == []


def test_kraken_ticker_ignores_other_channels_and_bad_prices():
    assert parse_kraken_ticker({"channel": "heartbeat"}, {"BTC/USD": "btc"}) == []
    message = {
        "channel": "ticker",
        "type": "update",
        "data": [{"symbol": "BTC/USD", "last": "not-a-number"}],
    }
    assert parse_kraken_ticker(message, {"BTC/USD": "btc"}) == []
    message = {
        "channel": "ticker",
        "type": "update",
        "data": [{"symbol": "BTC/USD", "last": 0}],
    }
    assert parse_kraken_ticker(message, {"BTC/USD": "btc"}) == []


def test_coinbase_ticker_and_heartbeat_both_carry_a_price():
    products = {"DOGE-USD": "doge"}
    asset, price, _ts = parse_coinbase_ticker(
        {"type": "ticker", "product_id": "DOGE-USD", "price": "0.1234"}, products
    )[0]
    assert (asset, price) == ("doge", 0.1234)
    # The heartbeat channel is what keeps a quiet product from looking dead.
    asset, price, _ts = parse_coinbase_ticker(
        {"type": "heartbeat", "product_id": "DOGE-USD", "price": "0.1250"}, products
    )[0]
    assert (asset, price) == ("doge", 0.1250)
    assert parse_coinbase_ticker({"type": "subscriptions"}, products) == []
    assert parse_coinbase_ticker(
        {"type": "ticker", "product_id": "ETH-USD", "price": "1"}, products
    ) == []


def test_extract_path_walks_dicts_and_lists():
    payload = {"data": [{"last": "47001.25"}], "price": 12.5}
    assert extract_path(payload, "price") == 12.5
    assert extract_path(payload, "data.0.last") == 47001.25
    assert extract_path(payload, "data.9.last") is None
    assert extract_path(payload, "nope") is None
    assert extract_path(payload, "price.deeper") is None


def test_parse_timestamp_handles_seconds_and_milliseconds():
    # 2026-12-20T00:00:00Z
    assert parse_timestamp({"time": "2026-12-20T00:00:00Z"}) == 1797724800.0
    assert parse_timestamp({"timestamp": 1797724800000}) == 1797724800.0
    assert parse_timestamp({"timestamp": 1797724800}) == 1797724800.0
    assert parse_timestamp({}, default=42.0) == 42.0


# --------------------------------------------------------------- wiring
def test_build_alt_feeds_groups_the_kraken_assets_into_one_socket():
    cfg = {
        "sources": {
            "btc": {"kind": "kraken_ws", "symbol": "BTC/USD"},
            "eth": {"kind": "kraken_ws", "symbol": "ETH/USD"},
            "doge": {"kind": "coinbase_ws", "product": "DOGE-USD"},
            "gold": {"kind": "rest_json", "url": "https://example.invalid/price/XAU"},
        }
    }
    feeds, sources = build_alt_feeds(cfg, ["btc", "eth", "doge", "gold"])
    assert set(feeds) == {"btc", "eth", "doge", "gold"}
    kraken = [s for s in sources if isinstance(s, KrakenSource)]
    assert len(kraken) == 1
    assert kraken[0].symbols == {"btc": "BTC/USD", "eth": "ETH/USD"}
    coinbase = [s for s in sources if isinstance(s, CoinbaseSource)]
    assert len(coinbase) == 1
    assert coinbase[0].products == {"doge": "DOGE-USD"}
    # every feed knows the source that feeds it
    assert feeds["btc"].source is kraken[0]
    assert feeds["gold"].source is not kraken[0]


def test_build_alt_feeds_skips_an_asset_without_a_source():
    feeds, _sources = build_alt_feeds({"sources": {}}, ["btc"])
    assert feeds == {}


def test_the_source_maps_the_symbol_back_to_the_asset():
    """
    The subscription needs asset -> symbol, the parser symbol -> asset.

    Both directions are needed, and getting them mixed up is silent: the
    socket connects, the messages arrive, and nothing is ever priced.
    """
    feeds, sources = build_alt_feeds(
        {"sources": {"btc": {"kind": "kraken_ws", "symbol": "BTC/USD"}}}, ["btc"]
    )
    kraken = [s for s in sources if isinstance(s, KrakenSource)][0]
    assert kraken.symbols == {"btc": "BTC/USD"}
    assert kraken.symbol_to_asset == {"BTC/USD": "btc"}
    feed = feeds["btc"]
    kraken._handle(
        json.dumps(
            {
                "channel": "ticker",
                "type": "snapshot",
                "data": [{"symbol": "BTC/USD", "last": 47000.5, "timestamp": "2026-12-20T00:00:00Z"}],
            }
        )
    )
    assert feed.series.last_price() == 47000.5


def test_a_refused_kraken_symbol_only_kills_that_asset():
    """One unsupported pair must not silence the other assets."""
    feeds, sources = build_alt_feeds(
        {
            "sources": {
                "btc": {"kind": "kraken_ws", "symbol": "BTC/USD"},
                "hype": {"kind": "kraken_ws", "symbol": "HYPE/USD"},
            }
        },
        ["btc", "hype"],
    )
    kraken = [s for s in sources if isinstance(s, KrakenSource)][0]
    kraken._handle(
        json.dumps(
            {
                "method": "subscribe",
                "result": {"channel": "ticker", "symbol": "HYPE/USD", "error": "not supported"},
                "success": False,
                "error": "Currency pair not supported",
            }
        )
    )
    assert feeds["hype"].last_error
    assert feeds["btc"].last_error is None


def test_a_refusal_that_names_the_symbol_in_the_top_level_kills_that_asset():
    """
    This is the shape Kraken really answers with (measured 2026-12-20).

    The refused pair is in the top level of the answer, not in the result.
    """
    feeds, sources = build_alt_feeds(
        {
            "sources": {
                "btc": {"kind": "kraken_ws", "symbol": "BTC/USD"},
                "doge": {"kind": "kraken_ws", "symbol": "DOGE/USD"},
            }
        },
        ["btc", "doge"],
    )
    kraken = [s for s in sources if isinstance(s, KrakenSource)][0]
    kraken._handle(
        json.dumps(
            {
                "error": "Currency pair not supported NOPE/USD",
                "method": "subscribe",
                "success": False,
                "symbol": "DOGE/USD",
            }
        )
    )
    assert feeds["doge"].last_error
    assert feeds["doge"].connected is False
    assert feeds["doge"].subscribed is False
    assert feeds["btc"].last_error is None
    assert feeds["btc"].subscribed is not False


def test_a_refusal_without_a_symbol_kills_nothing():
    """
    A failure that names no pair is not about one of our assets.

    Asking for the (non-existing) heartbeat channel is answered like this,
    and marking every feed would silence a socket that works perfectly.
    """
    feeds, sources = build_alt_feeds(
        {"sources": {"btc": {"kind": "kraken_ws", "symbol": "BTC/USD"}}}, ["btc"]
    )
    kraken = [s for s in sources if isinstance(s, KrakenSource)][0]
    feed = feeds["btc"]
    feed.apply(47000.0, 1000.0)
    feed.connected = True

    kraken._handle(
        json.dumps(
            {
                "error": "Symbol(s) not found",
                "method": "subscribe",
                "success": False,
            }
        )
    )
    assert feed.last_error is None
    assert feed.connected is True
    assert feed.subscribed is not False


def test_a_heartbeat_does_not_revive_a_refused_symbol():
    """The socket may be alive while one of its symbols is not served."""
    feeds, sources = build_alt_feeds(
        {
            "sources": {
                "btc": {"kind": "kraken_ws", "symbol": "BTC/USD"},
                "doge": {"kind": "kraken_ws", "symbol": "DOGE/USD"},
            }
        },
        ["btc", "doge"],
    )
    kraken = [s for s in sources if isinstance(s, KrakenSource)][0]
    feeds["btc"].apply(47000.0, 1000.0)
    feeds["btc"].connected = True
    feeds["doge"].apply(0.12, 1000.0)
    feeds["doge"].connected = True

    kraken._handle(
        json.dumps(
            {
                "error": "Currency pair not supported DOGE/USD",
                "method": "subscribe",
                "success": False,
                "symbol": "DOGE/USD",
            }
        )
    )
    refused_at = feeds["doge"].refused_ts
    assert refused_at > 0

    # The heartbeat keeps coming - the other asset stays alive ...
    refused_age = feeds["doge"].stale_seconds()
    assert refused_age is not None
    kraken._handle(json.dumps({"channel": "heartbeat"}))
    assert feeds["btc"].stale_seconds() is not None
    assert feeds["btc"].stale_seconds() < 5.0
    assert feeds["btc"].connected is True
    # ... but the refused asset does not come back to life: the heartbeat
    # does not reset the refusal, so the asset keeps ageing.
    assert feeds["doge"].connected is False
    assert feeds["doge"].stale_seconds() >= refused_age
    assert feeds["doge"].subscribed is False
    assert feeds["btc"].subscribed is not False


def test_the_subscription_is_acknowledged_per_symbol():
    """Kraken confirms every symbol with a message of its own."""
    feeds, sources = build_alt_feeds(
        {"sources": {"btc": {"kind": "kraken_ws", "symbol": "BTC/USD"}}}, ["btc"]
    )
    kraken = [s for s in sources if isinstance(s, KrakenSource)][0]
    kraken._handle(
        json.dumps(
            {
                "method": "subscribe",
                "result": {
                    "channel": "ticker",
                    "event_trigger": "trades",
                    "snapshot": True,
                    "symbol": "BTC/USD",
                },
                "success": True,
            }
        )
    )
    assert feeds["btc"].subscribed is True
    assert "BTC/USD" in kraken.subscribed_symbols


def test_the_alternative_prices_go_into_their_own_history_file(tmp_path: Path):
    """The Pyth history is the settlement baseline - the two must not mix."""
    feeds, _sources = build_alt_feeds(
        {"sources": {"btc": {"kind": "kraken_ws", "symbol": "BTC/USD"}}},
        ["btc"],
        history_dir=str(tmp_path),
    )
    feed = feeds["btc"]
    assert feed.history_file is not None
    assert feed.history_file.name == "alt_btc.csv"
    assert feed.history_file != tmp_path / "price_btc.csv"


def test_resolve_proxy_prefers_the_configuration(monkeypatch):
    monkeypatch.setenv("ALT_PROXY", "http://env:1")
    assert resolve_proxy({"proxy": "http://cfg:2"}) == "http://cfg:2"
    assert resolve_proxy({}) == "http://env:1"
    monkeypatch.delenv("ALT_PROXY")
    monkeypatch.setenv("KALSHI_PROXY", "http://kalshi:3")
    assert resolve_proxy({}) == "http://kalshi:3"


def test_the_shipped_configuration_covers_the_seven_crypto_assets_only():
    """
    The metals are deliberately not in the overlay.

    They settle against the Pyth metal indices while the only free gold
    spot history is a gold token about +43 bps away from that value, and
    there is no free silver spot history at all - so a metal contract fed
    with a spot proxy would be priced against a different benchmark.
    """
    from k15m.config import Config

    config = Config.load(
        Path(__file__).resolve().parents[1] / "config.yaml", use_local_overlay=False
    )
    source_cfg = config.section("price_source")
    assert source_cfg.get("driver") == "alt"
    sources = source_cfg.get("sources") or {}
    assert set(sources) == {"btc", "eth", "xrp", "sol", "doge", "bnb", "hype"}
    assert "gold" not in sources and "silver" not in sources

    feeds, sources_built = build_alt_feeds(source_cfg, sorted(sources))
    assert set(feeds) == set(sources)
    # Every crypto asset reads from Kraken: its USD quotes sit closest to
    # the settlement basis and its heartbeat keeps a quiet market from
    # looking like a dead feed.
    assert len([s for s in sources_built if isinstance(s, KrakenSource)]) == 1
    assert len([s for s in sources_built if isinstance(s, CoinbaseSource)]) == 0
    kraken = [s for s in sources_built if isinstance(s, KrakenSource)][0]
    assert set(kraken.symbols) == {"btc", "eth", "xrp", "sol", "doge", "bnb", "hype"}
    assert kraken.symbols["doge"] == "DOGE/USD"


# --------------------------------------------------------------- the feed
def test_a_fresh_price_clears_the_error_state():
    feed = AltFeed(asset="btc", kind="kraken_ws", cfg={}, stale_after_s=90.0)
    feed.mark_error("kraken websocket error (HTTP 429)")
    assert feed.last_error is not None
    feed.apply(47000.0, 1000.0)
    assert feed.last_error is None
    assert feed.series.last_price() == 47000.0
    assert feed.stale_seconds(now=1001.0) == pytest.approx(1.0)
    assert feed.is_stale(now=1001.0) is False
    assert feed.is_stale(now=1200.0) is True


def test_the_feed_publishes_to_the_callback():
    seen = []
    feed = AltFeed(
        asset="btc",
        kind="kraken_ws",
        cfg={},
        on_price=lambda asset, ts, price: seen.append((asset, ts, price)),
    )
    feed.apply(47000.0, 1000.0)
    assert seen == [("btc", 1000.0, 47000.0)]


def test_describe_sources_names_the_source_and_its_age():
    feed = AltFeed(asset="btc", kind="kraken_ws", cfg={"source": "kraken"}, stale_after_s=90.0)
    feed.apply(47000.0, 1000.0)
    line = describe_sources({"btc": feed})[0]
    assert "kraken" in line
    assert "age=" in line
    assert "last_trade=" in line


# ------------------------------------------------------- the heartbeat
def test_a_heartbeat_keeps_a_quiet_market_alive():
    """
    A pair that does not trade must not look like a dead feed.

    Kraken pushes a heartbeat about once a second whether or not the pair
    traded, so the feed stays fresh while the price itself stays old.
    """
    feed = AltFeed(asset="bnb", kind="kraken_ws", cfg={}, stale_after_s=90.0)
    feed.apply(453.1, 1000.0)
    assert feed.is_stale(now=1100.0) is True   # no heartbeat yet

    feed.touch(1100.0)
    assert feed.is_stale(now=1100.0) is False
    assert feed.is_stale(now=1150.0) is False   # the socket is alive
    # ... but the price is still as old as the last trade.
    assert feed.price_age_seconds(now=1150.0) == pytest.approx(150.0)
    assert feed.series.last_price() == 453.1   # the heartbeat changed nothing


def test_a_heartbeat_does_not_publish_a_price():
    seen = []
    feed = AltFeed(
        asset="bnb",
        kind="kraken_ws",
        cfg={},
        on_price=lambda asset, ts, price: seen.append((asset, ts, price)),
    )
    feed.touch(1000.0)
    assert seen == []
    assert feed.series.last_price() is None


def test_the_kraken_source_turns_a_heartbeat_into_a_touch():
    feeds, sources = build_alt_feeds(
        {"sources": {"btc": {"kind": "kraken_ws", "symbol": "BTC/USD"}}}, ["btc"]
    )
    kraken = [s for s in sources if isinstance(s, KrakenSource)][0]
    feed = feeds["btc"]
    feed.apply(47000.0, 1000.0)

    kraken._handle(json.dumps({"channel": "heartbeat"}))
    # The socket is alive: the feed does not go stale.
    assert feed.stale_seconds() is not None
    assert feed.stale_seconds() < 5.0
    # The price is untouched.
    assert feed.series.last_price() == 47000.0


def test_the_kraken_source_still_reads_the_ticker():
    feeds, sources = build_alt_feeds(
        {"sources": {"btc": {"kind": "kraken_ws", "symbol": "BTC/USD"}}}, ["btc"]
    )
    kraken = [s for s in sources if isinstance(s, KrakenSource)][0]
    feed = feeds["btc"]
    kraken._handle(
        json.dumps(
            {
                "channel": "ticker",
                "type": "update",
                "data": [
                    {
                        "symbol": "BTC/USD",
                        "last": 47000.5,
                        "timestamp": "2026-12-20T00:21:06.065178Z",
                    }
                ],
            }
        )
    )
    assert feed.series.last_price() == 47000.5


# --------------------------------------------------------------- recording
def test_the_recording_says_where_the_price_came_from(tmp_path: Path):
    from k15m.replay import Recorder

    path = tmp_path / "session.jsonl"
    recorder = Recorder(str(path))
    recorder.pyth("btc", 1000.0, 47000.0, source="kraken")
    recorder.pyth("eth", 2000.0, 3000.0)
    recorder.flush()
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines[0]["src"] == "kraken"
    assert lines[0]["type"] == "pyth"
    assert "src" not in lines[1]


def test_the_old_recording_still_replays(tmp_path: Path):
    """A tick without a "src" field is still a normal price tick."""
    from k15m.replay import Recorder

    path = tmp_path / "session.jsonl"
    path.write_text(
        json.dumps({"ts": 1000.0, "type": "pyth", "asset": "btc", "price": 47000.0, "price_ts": 1000.0})
        + "\n",
        encoding="utf-8",
    )
    recorder = Recorder(str(path))
    recorder.pyth("btc", 1001.0, 47001.0, source="kraken")
    recorder.flush()
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines[0].get("src") is None
    assert lines[1]["src"] == "kraken"
