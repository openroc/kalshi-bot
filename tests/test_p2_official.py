"""
P2-2: the official reference sources of the Kalshi 15-minute contracts.

What is tested here:

* the parsers (``k15m/official.py``): the CF Benchmarks websocket message
  (the average over the last minute before a quarter-hour close is the
  settlement basis of the crypto series, the trailing average is not), the
  Pyth websocket message (a tick is an observation, never the settlement
  candle close) and the CF Benchmarks REST passthrough (whose shape is not
  documented - an unknown document is not searched for a plausible number),
* the transport per asset: the crypto series live in the CF Benchmarks
  feed, the metal series in the Pyth feed, an unknown series gets none,
* the client is OFF by default: with the switch off it makes no request at
  all and the journal stays exactly as it was,
* the reading travels into the notes of the journal row - as text, so the
  journal keeps its 21 columns - and it never decides an outcome.

The sources are served by Kalshi itself (the CF Benchmarks REST passthrough
and the two websocket channels), so the same Kalshi key is used - but the
CF passthrough needs an entitlement and the Pyth feed is paid ($1,000 a
month, the first seven days free).
"""

from __future__ import annotations

import asyncio
import json

import pytest
from conftest import series_from

from k15m.engine import Engine
from k15m.kalshi import Contract, KalshiClient
from k15m.logbook import Logbook
from k15m.official import (
    CF_INDEX_IDS,
    CF_REST,
    CF_WS,
    KIND_BASIS,
    KIND_OBSERVATION,
    PYTH_UNDERLYINGS,
    PYTH_WS,
    OfficialReading,
    OfficialReferenceClient,
    parse_cf_rest,
    parse_cf_value,
    parse_pyth_value,
)
from k15m.report import read_rows
from k15m.settings_store import SettingsStore
from k15m.setups import Candidate


# ------------------------------------------------------- the CF websocket
# The shape of a "cfbenchmarks_value" message (docs.kalshi.com, 2026-12-17).
CF_MESSAGE = {
    "type": "cfbenchmarks_value",
    "sid": 1,
    "seq": 42,
    "msg": {
        "index_id": "BRTI",
        "received_at": 1797484800000,
        "data": '{"time":1797484799000,"price":45055.84}',
        "avg_60s_data": {
            "value": "45055.91234567",
            "window_size": 59,
            "window_start_ts_ms": 1797484740000,
            "window_end_ts_exclusive": 1797484800000,
        },
        "last_60s_windowed_average_15min": {
            "value": "45055.84000000",
            "window_size": 60,
            "window_start_ts_ms": 1797484740000,
            "window_end_ts_exclusive": 1797484800000,
        },
    },
}


def test_the_last_minute_average_is_the_settlement_basis():
    """
    In the final minute before a quarter-hour close the channel carries
    the average over that minute - the settlement basis of the crypto
    series.
    """
    reading = parse_cf_value(CF_MESSAGE["msg"])
    assert reading is not None
    assert reading.kind == KIND_BASIS
    assert reading.key == "BRTI"
    # The digits of the source are kept - no rounding of our own.
    assert reading.value_text == "45055.84000000"
    assert reading.value == 45055.84
    assert reading.window_size == 60
    assert "CF Benchmarks RTI" in reading.source


def test_the_trailing_average_is_only_an_observation():
    """Outside the final minute there is no settlement basis - only a mean."""
    msg = dict(CF_MESSAGE["msg"])
    msg.pop("last_60s_windowed_average_15min")
    reading = parse_cf_value(msg)
    assert reading is not None
    assert reading.kind == KIND_OBSERVATION
    assert reading.value_text == "45055.91234567"
    # The index id itself is "BRTI", so the label of the basis ("CF Benchmarks
    # RTI") is what must not be here - this is a mean, not the basis.
    assert "Benchmarks RTI" not in reading.source


def test_a_cf_message_without_a_number_is_nothing():
    assert parse_cf_value(None) is None
    assert parse_cf_value({}) is None
    assert parse_cf_value({"index_id": "BRTI"}) is None


# ------------------------------------------------------- the Pyth websocket
PYTH_MESSAGE = {
    "type": "pyth_value",
    "sid": 2,
    "seq": 7,
    "msg": {
        "underlying_ticker": "Metal.Index.1OZGOLD/USD",
        "value_usd": "3350.12000000",
        "source_ts_ms": 1797484800000,
        "received_at": 1797484800100,
    },
}


def test_a_pyth_tick_is_an_observation():
    """
    A tick of the metal index is not the settlement candle close.

    The feed does not say when the exchange takes its close, so the tick
    is labelled as an observation - and it must never be presented as the
    settlement price.
    """
    reading = parse_pyth_value(PYTH_MESSAGE["msg"])
    assert reading is not None
    assert reading.kind == KIND_OBSERVATION
    assert reading.value_text == "3350.12000000"
    assert reading.value == 3350.12
    assert reading.key == "Metal.Index.1OZGOLD/USD"
    assert "settlement" not in reading.note_text().lower()


def test_a_pyth_message_without_a_value_is_nothing():
    assert parse_pyth_value(None) is None
    assert parse_pyth_value({"underlying_ticker": "Metal.XAU/USD"}) is None


# -------------------------------------------------------- the CF REST pass
def test_the_rest_passthrough_is_parsed_when_the_shape_is_known():
    """
    Kalshi returns the CF document under "data" but does not document its
    shape, so the few known shapes are recognized.
    """
    for payload in (
        {"data": {"value": "45055.84"}},
        {"data": {"payload": {"value": "45055.84"}}},
        {"data": {"values": [{"value": "45055.84"}]}},
        {"value": "45055.84"},
    ):
        reading = parse_cf_rest(payload, "BRTI")
        assert reading is not None, payload
        assert reading.value_text == "45055.84"
        assert reading.value == 45055.84


def test_an_unknown_payload_is_not_guessed():
    """
    A document this client does not know yields nothing.

    Digging a plausible number out of an unknown document would be worse
    than no reading at all: a wrong reference is a wrong measurement.
    """
    assert parse_cf_rest({"data": {"something": {"else": 42}}}, "BRTI") is None
    assert parse_cf_rest({"data": {}}, "BRTI") is None
    assert parse_cf_rest({}, "BRTI") is None
    assert parse_cf_rest(None, "BRTI") is None


# ------------------------------------------------------------ the transports
def _client(cfg=None, assets=("btc", "gold", "spx"), **kwargs) -> OfficialReferenceClient:
    return OfficialReferenceClient(
        cfg or {}, assets=list(assets), **kwargs
    )


def test_the_transport_follows_the_settlement_rule():
    """
    The crypto series live in the CF Benchmarks feed and the metal series
    in the Pyth feed - one global switch could only ever serve one of them.
    """
    client = _client()
    assert client.transport_for("btc") == CF_WS
    assert client.transport_for("gold") == PYTH_WS
    assert client.transport_for("silver") == PYTH_WS
    # A series the bot does not know gets no feed of another series.
    assert client.transport_for("spx") is None


def test_the_transport_can_be_chosen_per_asset():
    client = _client({"transports": {"btc": CF_REST, "gold": CF_WS}})
    assert client.transport_for("btc") == CF_REST
    assert client.transport_for("gold") == CF_WS
    # An asset that is not named keeps the default of its series.
    assert client.transport_for("eth") == CF_WS


def test_an_unknown_transport_is_dropped():
    client = _client({"transports": {"btc": "carrier_pigeon"}})
    assert client.transport_for("btc") is None


def test_the_index_ids_and_underlyings_are_the_official_ones():
    client = _client()
    assert client.index_id_for("btc") == "BRTI"
    assert client.index_id_for("eth") == "ETHUSD_RTI"
    assert client.underlying_for("gold") == "Metal.Index.1OZGOLD/USD"
    assert client.underlying_for("silver") == "Metal.Index.SILVER/USD"
    assert CF_INDEX_IDS["btc"] == "BRTI"
    assert PYTH_UNDERLYINGS["gold"] == "Metal.Index.1OZGOLD/USD"


# ----------------------------------------------------------- the client off
def test_a_disabled_client_makes_no_call():
    """
    The switch is off, so nothing is opened and nothing is asked for.
    """
    client = _client({"enabled": False})
    assert client.enabled is False
    asyncio.run(client.start())
    assert client._tasks == []
    assert client.calls == 0
    assert asyncio.run(client.reading_for("btc")) is None
    assert client.calls == 0


def test_the_shipped_configuration_keeps_the_official_sources_off(config):
    """The default of config.yaml: the bot reads no official source."""
    assert config.get("official.enabled", False) is False


# --------------------------------------------------- the freshness of a basis
#: The close the CF message of the test belongs to (unix seconds).
CF_WINDOW_END = 1797484800.0


def _cf_client(now: float) -> OfficialReferenceClient:
    """A client for the CF websocket that sees one message."""
    client = OfficialReferenceClient(
        {"enabled": True, "transports": {"btc": CF_WS}},
        assets=["btc"],
        clock=lambda: now,
    )
    client._handle(json.dumps(CF_MESSAGE), CF_WS)
    return client


def test_the_basis_of_the_running_quarter_is_used():
    """
    The average over the last minute before the close is the basis of the
    contract that is being settled - seconds after the close it is still
    the right one.
    """
    client = _cf_client(CF_WINDOW_END + 30.0)
    reading = asyncio.run(client.reading_for("btc"))
    assert reading is not None
    assert reading.kind == KIND_BASIS
    assert reading.value_text == "45055.84000000"


def test_the_basis_of_an_earlier_quarter_is_not_used():
    """
    The channel publishes a basis for every close.  The one of the quarter
    that is over must not be written into the journal as the basis of the
    next one - a stale number is worse than no number.
    """
    client = _cf_client(CF_WINDOW_END + 1000.0)
    assert asyncio.run(client.reading_for("btc")) is None


def test_a_fresh_observation_is_used_when_the_basis_is_too_old():
    """
    When the basis of the last quarter is too old, the newest observation
    of the source is used - it is labelled as an observation, not as the
    settlement basis.
    """
    client = _cf_client(CF_WINDOW_END + 1000.0)
    message = json.loads(json.dumps(CF_MESSAGE))
    message["msg"].pop("last_60s_windowed_average_15min")
    message["msg"]["received_at"] = int((CF_WINDOW_END + 1000.0) * 1000)
    client._handle(json.dumps(message), CF_WS)
    reading = asyncio.run(client.reading_for("btc"))
    assert reading is not None
    assert reading.kind == KIND_OBSERVATION
    assert reading.value_text == "45055.91234567"


# ---------------------------------------------------------- the client on
class FakeKalshi:
    """A Kalshi client that answers the CF passthrough with one document."""

    def __init__(self, payload=None) -> None:
        self.payload = payload if payload is not None else {}
        self.calls = 0
        self.index_ids = []

    async def get_cfbenchmarks_value(self, index_id: str) -> dict:
        self.calls += 1
        self.index_ids.append(index_id)
        return dict(self.payload)


def test_the_rest_passthrough_reads_through_the_kalshi_key():
    """
    One signed read of the CF Benchmarks passthrough.

    Every request costs 50 read tokens, so the reading is cached.
    """
    kalshi = FakeKalshi({"data": {"value": "45055.84"}})
    client = OfficialReferenceClient(
        {"enabled": True, "transports": {"btc": CF_REST}},
        kalshi_client=kalshi,
        assets=["btc"],
    )
    reading = asyncio.run(client.reading_for("btc"))
    assert reading is not None
    assert reading.value_text == "45055.84"
    assert kalshi.calls == 1
    assert kalshi.index_ids == ["BRTI"]
    # The second read comes from the cache - no second request.
    again = asyncio.run(client.reading_for("btc"))
    assert again is not None
    assert kalshi.calls == 1
    assert client.calls == 1


def test_a_missing_entitlement_is_not_guessed():
    """
    No entitlement (or a rate limited request) answers with nothing.

    The client says so instead of using a number it did not get.
    """
    kalshi = FakeKalshi({})
    client = OfficialReferenceClient(
        {"enabled": True, "transports": {"btc": CF_REST}},
        kalshi_client=kalshi,
        assets=["btc"],
    )
    reading = asyncio.run(client.reading_for("btc"))
    assert reading is None
    assert "no data" in (client.last_error or "")


def test_the_passthrough_is_signed_without_the_query_string(monkeypatch):
    """
    The signature covers "/trade-api/v2/cfbenchmarks/values" - the query
    string travels as a parameter and is not part of it.
    """
    signed = {}

    class FakeSigner:
        def headers(self, method, path):
            signed["method"] = method
            signed["path"] = path
            return {"KALSHI-ACCESS-KEY": "k"}

    monkeypatch.setattr("k15m.kalshi.load_signer_from_env", lambda: FakeSigner())
    client = KalshiClient({}, session=None)
    headers = client._headers("/cfbenchmarks/values")
    assert signed["method"] == "GET"
    assert signed["path"] == "/trade-api/v2/cfbenchmarks/values"
    assert "KALSHI-ACCESS-KEY" in headers


# ------------------------------------------------------------- the engine
class FakeTelegram:
    def __init__(self) -> None:
        self.messages = []

    async def send(self, text: str, chat_id=None) -> bool:
        self.messages.append(text)
        return True


class FakeMarketKalshi:
    """A Kalshi client that answers with one market payload (read only)."""

    def __init__(self, market=None) -> None:
        self.market = market if market is not None else {}
        self.calls = 0

    async def get_market(self, ticker: str) -> dict:
        self.calls += 1
        return dict(self.market)


class FakeOfficial:
    """The official client as the engine uses it."""

    def __init__(self, reading=None, enabled=True) -> None:
        self.reading = reading
        self.enabled = enabled
        self.calls = 0

    async def reading_for(self, asset):
        self.calls += 1
        return self.reading


def _contract(close_time: float, tag: str = "15") -> Contract:
    return Contract(
        ticker=f"KXGOLD15M-26DEC091200-{tag}",
        event_ticker="KXGOLD15M-26DEC091200",
        series_ticker="KXGOLD15M",
        target_price=2651.0,
        open_time=close_time - 900.0,
        close_time=close_time,
        yes_bid=8,
        yes_ask=10,
        no_bid=90,
        no_ask=92,
        volume=500,
    )


def _only(config, assets=("gold",), setups=("dip",)) -> None:
    for name in list(config.raw["assets"]):
        cfg = config.raw["assets"][name]
        for setup in ("dip", "momentum", "fade"):
            cfg["setups"].setdefault(setup, {})["enabled"] = setup in setups and name in assets
        cfg["enabled"] = name in assets


def _engine(config, tmp_path, now=1500.0, close_time=1900.0, market=None, official=None):
    _only(config)
    contracts = {"gold": _contract(close_time)}
    series = {"gold": series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])}
    config.raw["risk"]["max_alerts_per_window"] = 0
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=FakeTelegram(),
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts=contracts,
        series=series,
        kalshi_client=FakeMarketKalshi(market),
        clock=lambda: now,
        official_client=official,
    )
    return engine


def _fake_evaluator(entry=10, direction="YES"):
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


def _evaluators(monkeypatch):
    monkeypatch.setattr(
        "k15m.engine.EVALUATORS",
        {"dip": _fake_evaluator(10, "YES"), "momentum": _fake_evaluator(10, "NO")},
    )


FINALIZED_MARKET = {
    "ticker": "KXGOLD15M-26DEC091200-15",
    "status": "finalized",
    "result": "yes",
    "expiration_value": "2651.50",
    "close_time": "2026-12-09T12:00:00Z",
    "settlement_ts": "2026-12-09T12:00:07Z",
}


def test_the_reading_travels_into_the_notes(config, tmp_path, monkeypatch):
    """
    The reading is written into the notes - as text, so the journal keeps
    its 21 columns - and it does not change the outcome.
    """
    _evaluators(monkeypatch)
    config.raw["settlement"]["use_official_result"] = True
    reading = OfficialReading(
        asset="gold",
        source="Pyth Metal.Index.1OZGOLD/USD",
        key="Metal.Index.1OZGOLD/USD",
        value_text="2651.50000000",
        value=2651.5,
        ts=1900.0,
        kind=KIND_OBSERVATION,
    )
    official = FakeOfficial(reading)
    engine = _engine(config, tmp_path, now=1500.0, close_time=1900.0,
                     market=FINALIZED_MARKET, official=official)
    asyncio.run(engine.tick(1500.0))
    asyncio.run(engine.check_open_alerts(1901.0))
    rows = read_rows(engine.logbook.path)
    # The outcome is still the one of Kalshi.
    assert rows[0]["outcome"] == "win"
    assert rows[0]["pnl_cents"] == "90.0"
    assert "official source observation 2651.50000000" in rows[0]["notes"]
    assert "Pyth Metal.Index.1OZGOLD/USD" in rows[0]["notes"]
    # The journal keeps its columns.
    assert len(rows[0]) == 21


def test_the_reading_is_written_even_without_the_official_result(config, tmp_path, monkeypatch):
    """
    The reading is a measurement of the source, not a verdict - so it is
    written into the notes even when the bot books its own reading of the
    price (settlement.use_official_result off, the shipped default).
    """
    _evaluators(monkeypatch)
    config.raw["settlement"]["use_official_result"] = False
    reading = OfficialReading(
        asset="gold",
        source="Pyth Metal.Index.1OZGOLD/USD",
        key="Metal.Index.1OZGOLD/USD",
        value_text="2651.50000000",
        value=2651.5,
        ts=1900.0,
        kind=KIND_OBSERVATION,
    )
    official = FakeOfficial(reading)
    engine = _engine(config, tmp_path, now=1500.0, close_time=1900.0,
                     market=FINALIZED_MARKET, official=official)
    asyncio.run(engine.tick(1500.0))
    asyncio.run(engine.check_open_alerts(1901.0))
    rows = read_rows(engine.logbook.path)
    # The outcome is still the one of the bot's own reading - and the bot
    # read a price below its target, while Kalshi settled the contract the
    # other way round.  That gap is exactly what the note is there for.
    assert rows[0]["outcome"] == "loss"
    assert rows[0]["pnl_cents"] == "-10.0"
    assert "official source observation 2651.50000000" in rows[0]["notes"]
    assert len(rows[0]) == 21


def test_without_the_client_the_notes_stay_as_before(config, tmp_path, monkeypatch):
    """The default: no client, no reading, no extra words in the notes."""
    _evaluators(monkeypatch)
    config.raw["settlement"]["use_official_result"] = True
    engine = _engine(config, tmp_path, now=1500.0, close_time=1900.0,
                     market=FINALIZED_MARKET, official=None)
    asyncio.run(engine.tick(1500.0))
    asyncio.run(engine.check_open_alerts(1901.0))
    rows = read_rows(engine.logbook.path)
    assert rows[0]["outcome"] == "win"
    assert "official source" not in rows[0]["notes"]
    assert "official reference 2651.5" in rows[0]["notes"]


def test_a_disabled_client_is_never_asked(config, tmp_path, monkeypatch):
    """A client that is switched off is not even asked for a reading."""
    _evaluators(monkeypatch)
    config.raw["settlement"]["use_official_result"] = True
    official = FakeOfficial(enabled=False)
    engine = _engine(config, tmp_path, now=1500.0, close_time=1900.0,
                     market=FINALIZED_MARKET, official=official)
    asyncio.run(engine.tick(1500.0))
    asyncio.run(engine.check_open_alerts(1901.0))
    rows = read_rows(engine.logbook.path)
    assert official.calls == 0
    assert "official source" not in rows[0]["notes"]
