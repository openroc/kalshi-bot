"""
Tests for the Pyth entitlement handling.

A Pyth API key can be perfectly valid and still be refused a feed:
the metal *index* feeds need the "pyth-indices" entitlement group.  The
stream says so in two different ways and the feed must pass the reason
on to the health message instead of silently looking like "no data".
"""

from __future__ import annotations

import json

from k15m.pyth import FeedMeta, PythFeed


def _feed() -> PythFeed:
    feed = PythFeed(asset="gold", pyth_cfg={}, api_key="dummy")
    feed.meta = FeedMeta(
        symbol="Metal.Index.GOLD/USD",
        hermes_id="fa0f57505be633c026896e15afef2c7ce2cf8ff9a45349d1da737f4f01266b01",
        lazer_id=3153,
        exponent=-5,
        min_channel="fixed_rate@200ms",
    )
    return feed


def test_subscription_error_is_reported_as_the_reason():
    """A rejected subscription must name the entitlement group."""
    feed = _feed()
    raw = json.dumps({
        "type": "subscriptionError",
        "subscriptionId": 1,
        "error": (
            "No valid feeds to subscribe to: Not entitled: feed 3153 "
            "(no grant accepts this gated feed; it requires access to one of "
            'the following groups: ["pyth-indices"])'
        ),
    })

    feed._handle_ws(raw)

    assert feed.last_error is not None
    assert "Not entitled" in feed.last_error
    assert "pyth-indices" in feed.last_error


def test_ignored_not_entitled_feed_is_reported():
    """A feed dropped from a multi-feed subscription must be named too."""
    feed = _feed()
    raw = json.dumps({
        "type": "subscribedWithInvalidFeedIdsIgnored",
        "subscriptionId": 1,
        "subscribedFeedIds": [346],
        "ignoredInvalidFeedIds": {"unknownIds": [], "notEntitled": [3153]},
    })

    feed._handle_ws(raw)

    assert feed.last_error is not None
    assert "3153" in feed.last_error
    assert "not entitled" in feed.last_error.lower()


def test_a_foreign_ignored_feed_does_not_raise_an_error():
    """Only OUR feed being dropped is a problem."""
    feed = _feed()
    raw = json.dumps({
        "type": "subscribedWithInvalidFeedIdsIgnored",
        "subscriptionId": 1,
        "subscribedFeedIds": [346],
        "ignoredInvalidFeedIds": {"unknownIds": [], "notEntitled": [172]},
    })

    feed._handle_ws(raw)

    assert feed.last_error is None


def test_a_fresh_price_clears_an_older_error():
    """Once prices flow again the old reason must not linger."""
    feed = _feed()
    feed.last_error = "some old problem"

    feed._apply(2650.0, 1000.0)

    assert feed.last_error is None
