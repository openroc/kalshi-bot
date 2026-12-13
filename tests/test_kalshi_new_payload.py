"""
Regression tests for the 2026 Kalshi market payload shape.

The API moved to ISO-8601 timestamps, dollar prices ("0.7400") and float
volumes ("volume_fp") and dropped `series_ticker` from the market object.
The payload below is a verbatim capture of a live
`GET /trade-api/v2/markets?series_ticker=KXGOLD15M&status=open` answer.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from k15m.kalshi import _parse_ts, parse_contract, parse_target_price, to_cents

LIVE_MARKET = {
    "can_close_early": True,
    "close_time": "2026-12-11T10:00:00Z",
    "created_time": "2026-12-10T21:01:13.866735Z",
    "custom_strike": {"round_digits": "2"},
    "event_ticker": "KXGOLD15M-26DEC110500",
    "exchange_index": 2,
    "expected_expiration_time": "2026-12-11T10:05:00Z",
    "expiration_value": "",
    "floor_strike": 3725.5,
    "last_price_dollars": "0.7400",
    "latest_expiration_time": "2026-12-18T10:00:00Z",
    "market_type": "binary",
    "no_ask_dollars": "0.1300",
    "no_bid_dollars": "0.1200",
    "no_sub_title": "Target Price: $3,725.50",
    "notional_value_dollars": "1.0000",
    "occurrence_datetime": "2026-12-11T10:05:00Z",
    "open_interest_fp": "74401.88",
    "open_time": "2026-12-11T09:45:00Z",
    "previous_price_dollars": "0.0000",
    "price_level_structure": "tapered_deci_cent",
    "result": "",
    "rules_primary": (
        "If the close price of the 1-minute candlestick for Gold on Dec 11, 2026 "
        "at 5:00 AM EST is at least 3725.50 USD/t.oz, then the market resolves to Yes."
    ),
    "rules_secondary": "The settlement value is rounded to the nearest 2 decimal places.",
    "settlement_bounds_type": "default",
    "settlement_timer_seconds": 1,
    "status": "active",
    "strike_type": "greater_or_equal",
    "ticker": "KXGOLD15M-26DEC110500-00",
    "title": "Gold price up in next 15 mins?",
    "updated_time": "2026-12-11T09:45:16.41497Z",
    "volume_24h_fp": "118612.86",
    "volume_fp": "191105.65",
    "yes_ask_dollars": "0.7500",
    "yes_ask_size_fp": "754.80",
    "yes_bid_dollars": "0.7400",
    "yes_bid_size_fp": "2490.23",
    "yes_sub_title": "Target Price: $3,725.50",
}

UPCOMING_MARKET = {
    "close_time": "2026-12-11T22:00:00Z",
    "event_ticker": "KXGOLD15M-26DEC111700",
    "floor_strike": None,
    "last_price_dollars": "0.0000",
    "no_ask_dollars": "0.0000",
    "no_bid_dollars": "0.0000",
    "open_time": "2026-12-11T21:45:00Z",
    "status": "initialized",
    "ticker": "KXGOLD15M-26DEC111700-00",
    "title": "Gold price up in next 15 mins?",
    "volume_fp": "0.00",
    "yes_ask_dollars": "0.0000",
    "yes_bid_dollars": "0.0000",
}


def _iso(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=timezone.utc).timestamp()


def test_parse_ts_handles_iso_epoch_and_garbage():
    assert _parse_ts("2026-12-11T09:45:00Z") == _iso("2026-12-11T09:45:00Z")
    assert _parse_ts("2026-12-11T09:45:16.41497Z") == _iso("2026-12-11T09:45:16.41497Z")
    assert _parse_ts(1700000000) == 1700000000.0
    assert _parse_ts("1700000000") == 1700000000.0
    assert _parse_ts("2026-12-11 09:45:00") == _iso("2026-12-11T09:45:00Z")
    # A broken timestamp must never raise - it would kill the poll loop.
    assert _parse_ts("not a time") == 0.0
    assert _parse_ts(None) == 0.0
    assert _parse_ts("") == 0.0


def test_parse_contract_on_live_new_payload():
    contract = parse_contract(LIVE_MARKET, "KXGOLD15M")

    assert contract.ticker == "KXGOLD15M-26DEC110500-00"
    assert contract.event_ticker == "KXGOLD15M-26DEC110500"
    # The market object has no series_ticker - it is injected by the caller.
    assert contract.series_ticker == "KXGOLD15M"
    assert contract.target_price == 3725.5
    assert contract.open_time == _iso("2026-12-11T09:45:00Z")
    assert contract.close_time == _iso("2026-12-11T10:00:00Z")
    assert contract.yes_bid == 74
    assert contract.yes_ask == 75
    assert contract.no_bid == 12
    assert contract.no_ask == 13
    assert contract.last_price == 74
    assert contract.volume == 191105
    assert contract.status == "active"
    assert "resolves to Yes" in contract.rules
    assert contract.strike_minute == 0


def test_parse_contract_handles_initialized_market_without_quotes():
    contract = parse_contract(UPCOMING_MARKET, "KXGOLD15M")
    assert contract.status == "initialized"
    assert contract.target_price is None
    # A 0.0000 quote means "no market yet", not "free".
    assert contract.yes_bid is None
    assert contract.yes_ask is None
    assert contract.no_bid is None
    assert contract.no_ask is None
    assert contract.last_price is None
    assert contract.volume == 0


def test_old_payload_shape_still_works():
    contract = parse_contract(
        {
            "ticker": "KXSILVER15M-26NOV260115-15",
            "event_ticker": "KXSILVER15M-26NOV260115",
            "yes_bid": 8,
            "yes_ask": 12,
            "no_bid": 90,
            "no_ask": 94,
            "open_time": 1000,
            "close_time": 1900,
            "volume": 1234,
            "yes_sub_title": "Target Price: $41.767",
        }
    )
    assert contract.yes_bid == 8
    assert contract.yes_ask == 12
    assert contract.no_bid == 90
    assert contract.no_ask == 94
    assert contract.open_time == 1000.0
    assert contract.close_time == 1900.0
    assert contract.volume == 1234
    assert contract.target_price == 41.767
    assert contract.strike_minute == 15


def test_dollars_fields_win_over_cent_fields():
    market = dict(LIVE_MARKET)
    market["yes_bid"] = 5  # stale cents field
    contract = parse_contract(market, "KXGOLD15M")
    assert contract.yes_bid == 74


def test_target_price_from_floor_strike_and_sub_title():
    assert parse_target_price(LIVE_MARKET) == 3725.5
    assert parse_target_price({"floor_strike": "41.767"}) == 41.767
    assert parse_target_price({"no_sub_title": "Target Price: $3,725.50"}) == 3725.5
    assert parse_target_price({"rules_primary": "at least 2651.25 USD/t.oz"}) == 2651.25
    assert parse_target_price({}) is None


def test_to_cents_still_normalises_dollars():
    assert to_cents("0.7400") == 74
    assert to_cents(74) == 74


# ------------------------------------------------- dollar quotes of one dollar
def test_a_dollar_quote_of_one_dollar_is_one_hundred_cents():
    """
    A "*_dollars" field is always a dollar price.

    "1.0000" is $1.00 = 100c.  The generic heuristic of `to_cents` reads
    every value from 1 upwards as cents, so a certain market used to turn
    into a 1c quote - and a claim could miss its take profit because of it.
    """
    market = dict(LIVE_MARKET)
    market.update({
        "yes_ask_dollars": "1.0000",
        "yes_bid_dollars": "0.9900",
        "no_bid_dollars": "0.0000",
        "no_ask_dollars": "0.0000",
        "last_price_dollars": "1.0000",
    })
    contract = parse_contract(market, "KXGOLD15M")

    assert contract.yes_ask == 100
    assert contract.yes_bid == 99
    assert contract.last_price == 100
    # A quote of 0 still means "no market here".
    assert contract.no_bid is None
    assert contract.no_ask is None


def test_the_dollar_field_wins_over_the_cent_field_at_one_dollar():
    market = dict(LIVE_MARKET)
    market["yes_ask"] = 7  # stale cents field
    market["yes_ask_dollars"] = "1.0000"
    contract = parse_contract(market, "KXGOLD15M")
    assert contract.yes_ask == 100


def test_the_plain_fields_stay_cent_prices():
    """The older payloads quote cents - they must not be read as dollars."""
    contract = parse_contract({
        "ticker": "KXSILVER15M-26NOV260115-15",
        "yes_bid": 8,
        "yes_ask": 12,
        "no_bid": 90,
        "no_ask": 94,
    })
    assert contract.yes_bid == 8
    assert contract.yes_ask == 12
    assert contract.no_bid == 90
    assert contract.no_ask == 94


def test_the_websocket_ticker_reads_a_dollar_quote_of_one_dollar():
    """The websocket ticker uses the same reader as the REST snapshot."""
    from k15m.kalshi import Contract, MarketBook

    book = MarketBook()
    contract = Contract(ticker="KXGOLD15M-26DEC110500-00", series_ticker="KXGOLD15M")
    book.contracts[contract.ticker] = contract

    book.apply_ticker({
        "market_ticker": "KXGOLD15M-26DEC110500-00",
        "yes_ask_dollars": "1.0000",
        "yes_bid_dollars": "0.9600",
        "no_ask_dollars": "0.0400",
    })

    assert contract.yes_ask == 100
    assert contract.yes_bid == 96
    assert contract.no_ask == 4


class _StubClient:
    """Minimal stand-in for KalshiClient (no network in tests)."""

    def __init__(self, markets, last_error=None):
        self._markets = markets
        self.calls = []
        self.last_error = last_error

    async def get_markets(self, series_ticker, status="open", limit=100):
        self.calls.append((series_ticker, status, limit))
        if status == "open":
            return [m for m in self._markets if m.get("status") == "active"]
        return list(self._markets)

    async def get_events(self, series_ticker, status=None, limit=20):
        return []

    async def get_market(self, ticker):
        for market in self._markets:
            if market.get("ticker") == ticker:
                return market
        return {}


def _manager(markets):
    from k15m.kalshi import ContractManager, MarketBook

    client = _StubClient(markets)
    return ContractManager("gold", "KXGOLD15M", client, MarketBook()), client


def test_discover_picks_the_live_window():
    manager, client = _manager([UPCOMING_MARKET, LIVE_MARKET])
    now = _iso("2026-12-11T09:50:00Z")

    contract = asyncio.run(manager.discover(force=True, now=now))

    assert contract is not None
    assert contract.ticker == "KXGOLD15M-26DEC110500-00"
    assert contract.series_ticker == "KXGOLD15M"
    assert contract.yes_ask == 75
    assert client.calls[0][:2] == ("KXGOLD15M", "open")


def test_discover_falls_back_to_the_whole_series_when_open_is_empty():
    manager, client = _manager([UPCOMING_MARKET])
    now = _iso("2026-12-11T09:50:00Z")

    contract = asyncio.run(manager.discover(force=True, now=now))

    # The only market is the next window and it has no strike yet, so the
    # bot must keep waiting instead of switching to a useless contract.
    assert contract is None
    assert client.calls[1][:2] == ("KXGOLD15M", None)


def test_discover_names_the_next_listed_window():
    """Kalshi sometimes skips hours: the log must say when the next window is."""
    manager, client = _manager([UPCOMING_MARKET])
    now = _iso("2026-12-11T09:50:00Z")

    contract = asyncio.run(manager.discover(force=True, now=now))

    assert contract is None
    assert "no open window for KXGOLD15M" in manager.status_reason
    assert "next listed window closes 2026-12-11T22:00:00Z" in manager.status_reason


def test_discover_explains_a_series_without_any_listed_window():
    """No markets at all is not an error - it is a gap in Kalshi's listing."""
    manager, client = _manager([])
    now = _iso("2026-12-11T09:50:00Z")

    contract = asyncio.run(manager.discover(force=True, now=now))

    assert contract is None
    assert "lists no window for KXGOLD15M" in manager.status_reason


def test_discover_reports_a_real_api_error():
    """A broken connection must not be reported as "no window listed"."""
    from k15m.kalshi import ContractManager, MarketBook

    client = _StubClient([], last_error="connection refused")
    manager = ContractManager("gold", "KXGOLD15M", client, MarketBook())
    now = _iso("2026-12-11T09:50:00Z")

    contract = asyncio.run(manager.discover(force=True, now=now))

    assert contract is None
    assert "Kalshi API error: connection refused" in manager.status_reason
