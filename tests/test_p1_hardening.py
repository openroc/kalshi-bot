"""
The hardening of P1: the rate limiter, the disk and the two machines.

Three things are checked here:

* **P1-2** - a read that the rate limiter refuses (429) waits and asks
  again.  The wait honours the ``Retry-After`` of the server (in seconds
  and as an HTTP date), grows exponentially when the server says nothing
  and stays bounded, so a busy afternoon slows the reads down but never
  blocks the alert loop.
* **P1-5** - the recording is rotated by size and the rotated segments
  are still replayed in the order they were written.
* **P1-6** - the identity of the machine travels into the alert and into
  the notes of the journal row, and it is different on two machines.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest
from conftest import series_from

from k15m.engine import Engine
from k15m.kalshi import KalshiClient, parse_retry_after
from k15m.logbook import Logbook
from k15m.node import (
    alert_enabled,
    hostname_node_id,
    node_tag,
    resolve_node_id,
    sanitize_node_id,
)
from k15m.replay import Recorder, load_events, record_segments
from k15m.settings_store import SettingsStore
from k15m.setups import Candidate


# --------------------------------------------------------------- the fakes
class FakeResponse:
    def __init__(self, status: int, payload=None, headers=None) -> None:
        self.status = status
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}

    async def json(self, content_type=None):
        return self._payload

    async def text(self):
        return ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """A session that hands out the answers it was given, one by one."""

    def __init__(self, answers) -> None:
        self.answers = list(answers)
        self.calls = 0

    def get(self, url, **kwargs):
        self.calls += 1
        if self.answers:
            return self.answers.pop(0)
        return FakeResponse(200, {"ok": True})


def _client(answers) -> KalshiClient:
    return KalshiClient({"base_url": "https://example.invalid/trade-api/v2"}, FakeSession(answers))


@pytest.fixture()
def no_sleep(monkeypatch):
    """Record every wait instead of really waiting."""
    waits = []

    async def fake_sleep(delay, *args, **kwargs):
        waits.append(delay)
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return waits


# ------------------------------------------------------------ P1-2: 429
def test_retry_after_reads_a_number_of_seconds():
    assert parse_retry_after("5") == 5.0
    assert parse_retry_after(" 2.5 ") == 2.5
    assert parse_retry_after("0") == 0.0


def test_retry_after_reads_an_http_date():
    when = datetime.now(timezone.utc) + timedelta(seconds=30)
    parsed = parse_retry_after(format_datetime(when, usegmt=True))
    assert parsed is not None
    assert 25 <= parsed <= 31


def test_retry_after_ignores_what_it_cannot_read():
    assert parse_retry_after(None) is None
    assert parse_retry_after("") is None
    assert parse_retry_after("soon") is None


def test_a_rate_limited_read_waits_and_asks_again(no_sleep):
    session = FakeSession([
        FakeResponse(429, headers={"Retry-After": "3"}),
        FakeResponse(200, {"markets": []}),
    ])
    client = KalshiClient({"base_url": "https://example.invalid"}, session)
    payload = asyncio.run(client._get("/markets"))
    assert payload == {"markets": []}
    assert session.calls == 2
    assert no_sleep == [3.0]


def test_the_server_may_ask_for_a_wait_with_a_date(no_sleep):
    when = datetime.now(timezone.utc) + timedelta(seconds=10)
    session = FakeSession([
        FakeResponse(429, headers={"Retry-After": format_datetime(when, usegmt=True)}),
        FakeResponse(200, {"ok": True}),
    ])
    client = KalshiClient({"base_url": "https://example.invalid"}, session)
    assert asyncio.run(client._get("/markets")) == {"ok": True}
    assert len(no_sleep) == 1
    assert 5 <= no_sleep[0] <= 10


def test_the_wait_grows_when_the_server_says_nothing(no_sleep):
    session = FakeSession([
        FakeResponse(429),
        FakeResponse(429),
        FakeResponse(200, {"ok": True}),
    ])
    client = KalshiClient({"base_url": "https://example.invalid"}, session)
    assert asyncio.run(client._get("/markets")) == {"ok": True}
    assert no_sleep == [1.0, 2.0]


def test_the_waiting_time_of_one_request_is_bounded(no_sleep):
    session = FakeSession([FakeResponse(429) for _ in range(10)])
    client = KalshiClient({"base_url": "https://example.invalid"}, session)
    assert asyncio.run(client._get("/markets")) == {}
    # Three retries at most, and the total wait stays inside the budget.
    assert len(no_sleep) <= 3
    assert sum(no_sleep) <= 45.0


def test_a_very_long_wait_of_the_server_is_cut_off(no_sleep):
    session = FakeSession([FakeResponse(429, headers={"Retry-After": "600"})])
    client = KalshiClient({"base_url": "https://example.invalid"}, session)
    # The server asked for ten minutes - the read waits at most twenty
    # seconds and asks again.
    assert asyncio.run(client._get("/markets")) == {"ok": True}
    assert no_sleep == [20.0]


def test_a_cancelled_read_is_not_swallowed(monkeypatch):
    class Cancelling(FakeSession):
        def get(self, url, **kwargs):
            raise asyncio.CancelledError()

    client = KalshiClient({"base_url": "https://example.invalid"}, Cancelling([]))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(client._get("/markets"))


# --------------------------------------------------------- P1-5: the disk
def test_the_recording_is_rotated_by_size(tmp_path):
    path = tmp_path / "session.jsonl"
    recorder = Recorder(path, max_bytes=400, max_backups=3)
    for i in range(40):
        recorder.write({"ts": 1000.0 + i, "type": "tick"})
    recorder.close()

    segments = record_segments(path)
    assert len(segments) > 1, "the recording was not rotated"
    assert path.exists()
    for segment in segments:
        assert segment.exists()


def test_the_rotated_segments_are_replayed_in_the_order_they_were_written(tmp_path):
    path = tmp_path / "session.jsonl"
    recorder = Recorder(path, max_bytes=400, max_backups=5)
    for i in range(40):
        recorder.write({"ts": 1000.0 + i, "type": "tick", "i": i})
    recorder.close()

    events = load_events(path)
    assert len(events) == 40
    assert [e["i"] for e in events] == list(range(40))


def test_only_the_newest_segments_are_kept(tmp_path):
    path = tmp_path / "session.jsonl"
    recorder = Recorder(path, max_bytes=200, max_backups=2)
    for i in range(80):
        recorder.write({"ts": 1000.0 + i, "type": "tick"})
    recorder.close()
    rotated = [s for s in record_segments(path) if s != path]
    assert len(rotated) <= 2


def test_a_recording_without_a_rotation_is_read_as_before(tmp_path):
    path = tmp_path / "session.jsonl"
    path.write_text('{"ts": 1.0, "type": "tick"}\n{"ts": 2.0, "type": "tick"}\n', encoding="utf-8")
    events = load_events(path)
    assert [e["ts"] for e in events] == [1.0, 2.0]


def test_a_missing_recording_is_still_an_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_events(tmp_path / "nothing.jsonl")


# --------------------------------------------------------- P1-6: the node
def test_the_node_id_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("K15M_NODE_ID", "Mac 13!")
    assert resolve_node_id() == "mac-13"


def test_the_node_id_can_come_from_the_configuration(monkeypatch):
    monkeypatch.delenv("K15M_NODE_ID", raising=False)
    config = type("Cfg", (), {"get": staticmethod(lambda key, default=None: "win-box" if key == "node.id" else default)})()
    assert resolve_node_id(config) == "win-box"


def test_the_node_id_falls_back_to_the_hostname(monkeypatch):
    monkeypatch.delenv("K15M_NODE_ID", raising=False)
    first = resolve_node_id()
    second = resolve_node_id()
    assert first and first == second, "the node id must be stable across restarts"
    assert first == hostname_node_id()


def test_two_machines_do_not_share_a_name(monkeypatch):
    monkeypatch.setenv("K15M_NODE_ID", "node-a")
    first = resolve_node_id()
    monkeypatch.setenv("K15M_NODE_ID", "node-b")
    second = resolve_node_id()
    assert first != second


def test_the_name_is_safe_for_a_csv_column():
    assert sanitize_node_id("Mac 13 (work)") == "mac-13-work"
    assert node_tag("") == ""
    assert node_tag("win-1") == "node=win-1"


def test_a_muted_node_records_but_does_not_alert(config, tmp_path, monkeypatch):
    config.raw.setdefault("node", {})["alert_enabled"] = False
    assert alert_enabled(config) is False
    config.raw["node"]["alert_enabled"] = True
    assert alert_enabled(config) is True
    config.raw["node"]["alert_enabled"] = "false"
    assert alert_enabled(config) is False


def _only_gold_dip(config) -> None:
    for name in list(config.raw["assets"]):
        cfg = config.raw["assets"][name]
        for setup in ("dip", "momentum", "fade"):
            cfg["setups"].setdefault(setup, {})["enabled"] = setup == "dip" and name == "gold"
        cfg["enabled"] = name == "gold"


def _engine(config, tmp_path, node_id, now=1500.0):
    from k15m.kalshi import Contract

    contract = Contract(
        ticker="KXGOLD15M-26DEC091200-15",
        event_ticker="KXGOLD15M-26DEC091200",
        series_ticker="KXGOLD15M",
        target_price=2651.0,
        open_time=600.0,
        close_time=1900.0,
        yes_bid=8,
        yes_ask=10,
        no_bid=90,
        no_ask=92,
        volume=500,
    )
    return Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=None,
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": contract},
        series={"gold": series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])},
        clock=lambda: now,
        node_id=node_id,
    )


def _evaluator(monkeypatch):
    def evaluate(ctx):
        return Candidate(
            asset=ctx.asset,
            setup=ctx.setup,
            direction="YES",
            entry_ask=10,
            max_entry=15,
            take_profit_cents=0,
            target_price=ctx.contract.target_price,
            price_at_alert=ctx.price,
            minutes_left=ctx.minutes_left,
            reasons=["price -0.2% vs target 1.0"],
        )

    monkeypatch.setattr("k15m.engine.EVALUATORS", {"dip": evaluate})


def _notes(tmp_path):
    from k15m.report import read_rows

    rows = read_rows(tmp_path / "alerts.csv")
    return rows[0]["notes"] if rows else ""


def test_the_node_writes_its_name_into_the_notes_of_the_journal(config, tmp_path, monkeypatch):
    _only_gold_dip(config)
    _evaluator(monkeypatch)
    engine = _engine(config, tmp_path, "win-box")
    asyncio.run(engine.tick(1500.0))
    notes = _notes(tmp_path)
    assert "node=win-box" in notes
    # The reason of the alert stays in front - the settlement and the
    # report read the notes from the front.
    assert notes.startswith("price -0.2% vs target 1.0")


def test_two_nodes_write_two_names(config, tmp_path, monkeypatch):
    from k15m.report import read_rows

    _only_gold_dip(config)
    _evaluator(monkeypatch)
    asyncio.run(_engine(config, tmp_path, "win-box").tick(1500.0))
    asyncio.run(_engine(config, tmp_path, "mac-13").tick(1500.0))
    rows = read_rows(tmp_path / "alerts.csv")
    assert len(rows) == 2
    assert "node=win-box" in rows[0]["notes"]
    assert "node=mac-13" in rows[1]["notes"]


def test_the_node_writes_its_name_into_the_alert(config, tmp_path, monkeypatch):
    _only_gold_dip(config)
    _evaluator(monkeypatch)
    engine = _engine(config, tmp_path, "win-box")
    text = engine.format_alert(
        "gold",
        Candidate(
            asset="gold",
            setup="dip",
            direction="YES",
            entry_ask=10,
            max_entry=15,
            take_profit_cents=0,
            target_price=2651.0,
            price_at_alert=2650.0,
            minutes_left=6.0,
            reasons=["reason"],
        ),
        engine.contracts["gold"],
    )
    assert "Node: win-box" in text


def test_without_a_node_the_alert_looks_as_it_always_did(config, tmp_path, monkeypatch):
    _only_gold_dip(config)
    _evaluator(monkeypatch)
    engine = _engine(config, tmp_path, "")
    asyncio.run(engine.tick(1500.0))
    notes = _notes(tmp_path)
    assert "node=" not in notes
    assert notes == "price -0.2% vs target 1.0"


def test_a_muted_node_does_not_send_the_alert(config, tmp_path, monkeypatch):
    sent = []

    class FakeTelegram:
        async def send(self, text, chat_id=None):
            sent.append(text)
            return True

    _only_gold_dip(config)
    _evaluator(monkeypatch)
    engine = _engine(config, tmp_path, "mac-13")
    engine.telegram = FakeTelegram()
    engine.alert_enabled = False
    asyncio.run(engine.tick(1500.0))
    assert sent == []
    # The journal still knows that the signal was seen.
    assert "node=mac-13" in _notes(tmp_path)
