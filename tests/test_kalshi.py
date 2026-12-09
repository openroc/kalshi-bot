"""Tests for the Kalshi helpers - especially the read-only guard."""

from __future__ import annotations

import pytest

from k15m.kalshi import (
    ReadOnlyViolation,
    _assert_read_only,
    parse_contract,
    parse_target_price,
    to_cents,
)


def test_to_cents_handles_dollars_and_cents():
    assert to_cents("0.5600") == 56
    assert to_cents(0.56) == 56
    assert to_cents(56) == 56
    assert to_cents("56") == 56
    assert to_cents(None) is None
    assert to_cents("") is None


def test_read_only_guard_blocks_trading_paths():
    for path in ("/orders", "/portfolio/orders", "/cancel", "/fcm/orders", "/create_batch"):
        with pytest.raises(ReadOnlyViolation):
            _assert_read_only(path)


def test_read_only_guard_allows_market_data():
    for path in ("/markets", "/events", "/markets/KXGOLD15M-26DEC091200-15"):
        _assert_read_only(path)  # must not raise


def test_parse_target_price_from_sub_title():
    market = {"yes_sub_title": "Target Price: $41.767"}
    assert parse_target_price(market) == 41.767


def test_parse_target_price_from_rules():
    market = {"rules_primary": "Resolves Yes if the close price ... is at least 2651.25 USD/t.oz"}
    assert parse_target_price(market) == 2651.25


def test_parse_contract_reads_strike_minute():
    contract = parse_contract({
        "ticker": "KXSILVER15M-26NOV260115-15",
        "event_ticker": "KXSILVER15M-26NOV260115",
        "series_ticker": "KXSILVER15M",
        "yes_bid": 8,
        "yes_ask": 12,
        "no_bid": 90,
        "no_ask": 94,
        "open_time": 1000,
        "close_time": 1900,
        "yes_sub_title": "Target Price: $41.767",
    })
    assert contract.strike_minute == 15
    assert contract.target_price == 41.767
    assert contract.ask_for("NO") == 94
    assert abs(contract.minutes_left(1600) - 5.0) < 1e-6
