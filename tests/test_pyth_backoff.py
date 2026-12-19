"""
Tests for the Pyth handshake backoff (P1-2).

Nine assets share one gateway.  When every feed reconnected on its own
schedule the gateway answered "HTTP 429" and the feeds kept the wave up:
every feed had its own timer, nothing was randomised, and the server's
own "Retry-After" was never read.  These tests pin down the three rules
that replace it: a shared pacer, a shared brake and a jittered backoff.
"""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

from k15m import pyth
from k15m.pyth import FeedMeta, PythFeed


@pytest.fixture(autouse=True)
def _reset_shared_state():
    """The pacer and the brake are process wide - start every test clean."""
    pyth._PACER._last = 0.0
    pyth._BRAKE._until = 0.0
    yield
    pyth._PACER._last = 0.0
    pyth._BRAKE._until = 0.0


class _FakeResponse:
    def __init__(self, status: int = 429, headers=None) -> None:
        self.status = status
        self.headers = headers or {}


class _FakeStatusError(Exception):
    """What websockets raises when the handshake is refused."""

    def __init__(self, status: int, headers=None) -> None:
        super().__init__(f"server rejected WebSocket connection: HTTP {status}")
        self.status = status
        self.response = _FakeResponse(status, headers)


def test_a_429_is_recognised():
    assert pyth._is_rate_limited(_FakeStatusError(429)) is True


def test_a_refusal_that_is_not_a_429_is_not_rate_limited():
    assert pyth._is_rate_limited(_FakeStatusError(403)) is False


def test_the_retry_after_of_the_server_is_read():
    """The gateway says how long to wait - we listen."""
    exc = _FakeStatusError(429, {"Retry-After": "17"})
    assert pyth._retry_after_seconds(exc) == 17.0


def test_a_missing_retry_after_is_none():
    assert pyth._retry_after_seconds(_FakeStatusError(429)) is None
    assert pyth._retry_after_seconds(Exception("boom")) is None


def test_the_jitter_stays_inside_the_band():
    """The wait is randomised, but never shorter than the base."""
    for _ in range(200):
        value = pyth._jittered(10.0)
        assert 6.5 <= value <= 13.5
    assert pyth._jittered(0.0) >= 0.5


def test_the_pacer_keeps_two_handshakes_apart():
    """The gateway must see a trickle, not a wave."""

    async def _run() -> float:
        pacer = pyth._HandshakePacer(gap_s=0.2)
        start = time.monotonic()
        await pacer.wait()
        await pacer.wait()
        return time.monotonic() - start

    elapsed = asyncio.run(_run())
    assert elapsed >= 0.2


def test_the_brake_stops_every_feed_of_the_process():
    """One 429 is an answer about the gateway, not about one asset."""

    async def _run() -> float:
        await pyth._BRAKE.suspend(30.0)
        return pyth._BRAKE.remaining()

    remaining = asyncio.run(_run())
    assert remaining > 29.0


def test_the_same_error_is_not_logged_over_and_over(caplog):
    """Nine refused feeds must not write 22 MB of log (P1-5, same cause)."""
    feed = PythFeed(asset="btc", pyth_cfg={}, api_key="dummy")
    with caplog.at_level(logging.WARNING, logger="k15m.pyth"):
        for _ in range(5):
            feed._log_error(RuntimeError("server rejected WebSocket connection: HTTP 429"), 30.0)
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1

    # A different reason is logged right away.
    with caplog.at_level(logging.WARNING, logger="k15m.pyth"):
        feed._log_error(RuntimeError("connection reset"), 30.0)
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 2


def test_every_handshake_is_counted(caplog):
    """
    The throttled error lines cannot show the load - the counter can.

    The error lines are written once a minute, so a gateway that is hit
    hard and one that is hit gently look the same in the log.  The
    counter says how many handshakes were really tried.
    """
    feed = PythFeed(asset="btc", pyth_cfg={}, api_key="dummy")
    with caplog.at_level(logging.INFO, logger="k15m.pyth"):
        for _ in range(5):
            feed._count_attempt()
    # Nothing is written before a full minute has passed.
    assert not [r for r in caplog.records if "handshakes" in r.getMessage()]

    feed._attempts_window_start = time.time() - 61.0
    with caplog.at_level(logging.INFO, logger="k15m.pyth"):
        feed._count_attempt()
    lines = [r for r in caplog.records if "handshakes" in r.getMessage()]
    assert len(lines) == 1
    assert ": 6" in lines[0].getMessage()
    # The counter starts over after it has spoken.
    assert feed._attempts == 0


class _FakeRestResponse:
    def __init__(self, status: int) -> None:
        self.status = status
        self.headers: dict = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return {"parsed": []}


class _FakeRestSession:
    """A session that answers with one status and then stops the feed."""

    def __init__(self, status: int, feed: PythFeed) -> None:
        self.status = status
        self.feed = feed
        self.calls = 0

    def get(self, url, headers=None, timeout=None):
        self.calls += 1
        self.feed._stopping = True
        return _FakeRestResponse(self.status)


def test_a_rest_403_says_the_feed_is_not_entitled():
    """A 403 cannot be fixed by polling again - say so instead."""
    feed = PythFeed(asset="gold", pyth_cfg={}, api_key="dummy")
    feed.meta = FeedMeta(
        symbol="Metal.XAU/USD",
        hermes_id="fa0f57505be633c026896e15afef2c7ce2cf8ff9a45349d1da737f4f01266b01",
        lazer_id=346,
        exponent=-5,
        min_channel="fixed_rate@200ms",
    )
    session = _FakeRestSession(403, feed)

    asyncio.run(feed._rest_loop(session))  # type: ignore[arg-type]

    assert feed.last_error is not None
    assert "403" in feed.last_error
    assert "not entitled" in feed.last_error
    assert session.calls == 1


def test_a_rest_429_suspends_the_shared_brake():
    """A rate limited REST read stops the other feeds too."""

    async def _run() -> float:
        feed = PythFeed(asset="btc", pyth_cfg={}, api_key="dummy")
        feed.meta = FeedMeta(
            symbol="Crypto.BTC/USD",
            hermes_id="e62df6c8b4a8",
            lazer_id=1,
            exponent=-8,
            min_channel="fixed_rate@200ms",
        )
        session = _FakeRestSession(429, feed)
        await feed._rest_loop(session)  # type: ignore[arg-type]
        return pyth._BRAKE.remaining()

    remaining = asyncio.run(_run())
    assert remaining > 0.0
