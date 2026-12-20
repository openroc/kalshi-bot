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
    assert source_cfg.get("driver") == "pyth"
    sources = source_cfg.get("sources") or {}
    assert set(sources) == {"btc", "eth", "xrp", "sol", "doge", "bnb", "hype"}
    assert "gold" not in sources and "silver" not in sources

    feeds, sources_built = build_alt_feeds(source_cfg, sorted(sources))
    assert set(feeds) == set(sources)
    assert len([s for s in sources_built if isinstance(s, KrakenSource)]) == 1
    assert len([s for s in sources_built if isinstance(s, CoinbaseSource)]) == 1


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
