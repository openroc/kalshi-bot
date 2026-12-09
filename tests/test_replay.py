"""End-to-end test: a synthetic session must produce a journaled alert."""

from __future__ import annotations

import asyncio

from k15m.engine import Engine
from k15m.logbook import Logbook
from k15m.replay import Recorder, ReplayDriver, load_events, synthesize_session


class FakeTelegram:
    def __init__(self) -> None:
        self.messages = []

    async def send(self, text: str, chat_id=None) -> bool:
        self.messages.append(text)
        return True


def test_demo_session_produces_alerts(tmp_path, config):
    session = synthesize_session(tmp_path / "session.jsonl", assets=["gold"], windows=2)
    events = load_events(session)
    assert events

    tg = FakeTelegram()
    engine = Engine(
        config=config,
        settings=None,
        telegram=tg,
        logbook=Logbook(tmp_path / "alerts.csv"),
    )
    fired = asyncio.run(ReplayDriver(engine, events).run())
    assert fired, "the demo session should trigger the dip setup"
    assert any("[GOLD 15M]" in m for m in tg.messages)

    rows = engine.logbook.recent(20)
    assert rows
    assert rows[0]["setup"] == "dip"
    assert rows[0]["direction"] == "YES"


def test_recorder_roundtrip(tmp_path, contract):
    recorder = Recorder(tmp_path / "rec.jsonl")
    recorder.pyth("gold", 1000.0, 2650.0)
    recorder.market("gold", contract)
    recorder.close()

    events = load_events(tmp_path / "rec.jsonl")
    assert events[0]["type"] == "pyth"
    assert events[0]["price"] == 2650.0
    assert events[1]["type"] == "market"
    assert events[1]["ticker"] == contract.ticker
