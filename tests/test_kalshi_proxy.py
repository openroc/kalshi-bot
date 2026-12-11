"""
Tests for the Kalshi proxy support and the transport error wording.

On a mainland-China connection the Kalshi hosts are blocked, so the bot
has two ways out: a proxy, or a VPS.  Either way it must *say* what is
wrong instead of logging "TimeoutError()".
"""

from __future__ import annotations

import asyncio
import os

from k15m.kalshi import KalshiClient, describe_transport_error


class _BoomSession:
    """A session whose GET always fails (simulates a blocked network)."""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None, proxy=None):
        self.calls.append({"url": url, "proxy": proxy})

        class _Ctx:
            async def __aenter__(self):
                raise self_exc

            async def __aexit__(self, *args):
                return False

        self_exc = self.exc
        return _Ctx()


def test_the_proxy_is_passed_to_every_request():
    """The proxy must reach the aiohttp call, otherwise it does nothing."""
    session = _BoomSession(OSError("boom"))
    client = KalshiClient({"proxy": "http://127.0.0.1:7890"}, session=session)  # type: ignore[arg-type]

    asyncio.run(client._get("/markets", {"series_ticker": "KXGOLD15M"}))

    assert session.calls, "no request was made"
    assert session.calls[0]["proxy"] == "http://127.0.0.1:7890"


def test_no_proxy_by_default(monkeypatch):
    # The machine's own .env may set a proxy - the test must not depend on it.
    monkeypatch.delenv("KALSHI_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    session = _BoomSession(OSError("boom"))
    client = KalshiClient({}, session=session)  # type: ignore[arg-type]

    asyncio.run(client._get("/markets", {}))

    assert session.calls[0]["proxy"] is None


def test_the_proxy_can_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("KALSHI_PROXY", "http://127.0.0.1:1080")
    session = _BoomSession(OSError("boom"))
    client = KalshiClient({}, session=session)  # type: ignore[arg-type]

    assert client.proxy == "http://127.0.0.1:1080"


def test_a_timeout_is_explained_in_plain_words():
    """'TimeoutError()' is useless; the message must name the cause."""
    message = describe_transport_error(asyncio.TimeoutError())

    assert "timed out" in message
    assert "VPS" in message
    assert "proxy" in message


def test_a_refused_connection_is_explained():
    message = describe_transport_error(
        OSError("Cannot connect to host external-api.kalshi.com:443 ssl:default")
    )

    assert "refused" in message
    assert "proxy" in message


def test_an_unknown_error_is_passed_through():
    message = describe_transport_error(ValueError("something odd"))

    assert "something odd" in message


def test_the_client_records_a_readable_error():
    session = _BoomSession(asyncio.TimeoutError())
    client = KalshiClient({}, session=session)  # type: ignore[arg-type]

    payload = asyncio.run(client._get("/markets", {}))

    assert payload == {}
    assert client.last_error and "timed out" in client.last_error


def test_the_preflight_reports_an_unreachable_host():
    session = _BoomSession(asyncio.TimeoutError())
    client = KalshiClient({}, session=session)  # type: ignore[arg-type]

    reason = asyncio.run(client.preflight(timeout_s=1.0))

    assert reason is not None
    assert "timed out" in reason


def test_the_preflight_says_nothing_when_the_api_answers():
    class _OkSession:
        def get(self, url, params=None, headers=None, timeout=None, proxy=None):
            class _Ctx:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

                async def text(self):
                    return "{}"

            return _Ctx()

    client = KalshiClient({}, session=_OkSession())  # type: ignore[arg-type]

    assert asyncio.run(client.preflight(timeout_s=1.0)) is None


def test_the_preflight_only_reads():
    """The preflight must never touch an order endpoint."""
    session = _BoomSession(OSError("boom"))
    client = KalshiClient({}, session=session)  # type: ignore[arg-type]

    asyncio.run(client.preflight(timeout_s=1.0))

    assert session.calls
    assert "/markets" in session.calls[0]["url"]
    assert "order" not in session.calls[0]["url"].lower()
    assert "trade" not in session.calls[0]["url"].lower().replace("trade-api", "")
