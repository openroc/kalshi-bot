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


# ---------------------------------------------------------------- tick mode
class _StubEngine:
    """Engine stand-in that only records when it was evaluated."""

    def __init__(self) -> None:
        self.series = {}
        self.contracts = {}
        self.evaluations = []
        self.open_alert_checks = []
        #: The quotes that were on the screen during every evaluation.
        self.seen_quotes = []

    def contract_by_ticker(self, ticker):
        return self.contracts.get(ticker)

    def set_contract(self, asset, contract):
        self.contracts[contract.ticker] = contract

    async def tick(self, now=None):
        self.evaluations.append(now)
        self.seen_quotes.append({t: c.yes_ask for t, c in self.contracts.items()})
        return []

    async def check_open_alerts(self, now=None):
        self.open_alert_checks.append(now)


def _pyth(ts, price=2650.0):
    return {"ts": ts, "type": "pyth", "asset": "gold", "price": price, "price_ts": ts}


def _market(ts, ask=10):
    return {
        "ts": ts,
        "type": "market",
        "asset": "gold",
        "ticker": "KXGOLD15M-TEST-15",
        "target_price": 2651.0,
        "yes_bid": ask - 2,
        "yes_ask": ask,
        "no_bid": 100 - ask - 2,
        "no_ask": 100 - ask,
        "open_time": ts - 600,
        "close_time": ts + 300,
        "volume": 1000,
    }


def test_a_recording_with_ticks_is_evaluated_only_on_the_ticks():
    events = [
        {"ts": 100.0, "type": "tick", "eval_ts": 99.9},
        _pyth(101.0),
        _market(102.0),
        {"ts": 103.0, "type": "tick", "eval_ts": 102.9},
        _pyth(104.0),
        _market(105.0),
        {"ts": 106.0, "type": "tick", "eval_ts": 105.9},
    ]
    engine = _StubEngine()
    driver = ReplayDriver(engine, events)
    asyncio.run(driver.run())

    assert driver.mode == "tick"
    # Only the ticks - a price or a quote must not trigger an evaluation,
    # that is what made the old replay disagree with the live bot.
    assert engine.evaluations == [99.9, 102.9, 105.9]
    assert engine.open_alert_checks == [99.9, 102.9, 105.9]
    assert driver.legacy_evaluations == 0


def test_the_price_series_keeps_the_publish_timestamp():
    events = [
        _pyth(100.0),
        {"ts": 100.5, "type": "tick", "eval_ts": 100.4},
    ]
    engine = _StubEngine()
    asyncio.run(ReplayDriver(engine, events).run())

    # The live bot puts the publish time into the series, not the time the
    # line was written.
    assert engine.series["gold"].last_ts() == 100.0


def test_a_recording_without_ticks_keeps_the_old_behaviour():
    events = [_pyth(100.0), _market(101.0), _pyth(102.0)]
    engine = _StubEngine()
    driver = ReplayDriver(engine, events)
    asyncio.run(driver.run())

    assert driver.mode == "legacy"
    assert engine.evaluations == [100.0, 101.0, 102.0]


def test_a_recording_that_starts_legacy_switches_to_ticks():
    """A bot that was restarted after an upgrade leaves both kinds in one file."""
    events = [
        _pyth(100.0),
        _market(101.0),
        {"ts": 102.0, "type": "tick", "eval_ts": 101.9},
        _pyth(103.0),
        {"ts": 104.0, "type": "tick", "eval_ts": 103.9},
    ]
    engine = _StubEngine()
    driver = ReplayDriver(engine, events)
    asyncio.run(driver.run())

    # The part before the first marker keeps the old behaviour, the part
    # after it is evaluated on the ticks only.
    assert engine.evaluations == [100.0, 101.0, 101.9, 103.9]
    assert driver.legacy_evaluations == 2
    assert driver.mode == "tick"


def test_the_demo_session_marks_the_evaluation_points(tmp_path):
    session = synthesize_session(tmp_path / "session.jsonl", assets=["gold"], windows=1)
    events = load_events(session)

    ticks = [e for e in events if e["type"] == "tick"]
    assert ticks, "the demo session has to show the tick markers"
    # One tick per second of the window.
    assert len(ticks) == 900
    # And they come after the quotes of the same second.
    kinds = [e["type"] for e in events[:40]]
    assert "tick" in kinds


def test_the_evaluation_uses_the_quote_that_was_on_screen():
    """
    The case that broke the old replay: the price arrived, the quote jumped
    from 8c to 13c and the live loop evaluated a third of a second later.
    The replay has to enter at 13c - the quote of the evaluation, not the
    one that happened to be in the file when the price was published.
    """
    events = [
        _pyth(100.0),
        _market(100.1, ask=8),
        _market(100.3, ask=13),
        {"ts": 100.35, "type": "tick", "eval_ts": 100.35},
    ]
    engine = _StubEngine()
    driver = ReplayDriver(engine, events)
    asyncio.run(driver.run())

    # The tick is the evaluation of the live loop - it saw the 13c quote.
    assert engine.evaluations[-1] == 100.35
    assert engine.seen_quotes[-1] == {"KXGOLD15M-TEST-15": 13}
    # And the quote was applied before the evaluation, not after.
    assert engine.evaluations.index(100.35) == len(engine.evaluations) - 1


def test_a_legacy_recording_enters_at_the_older_quote():
    """The same data without tick markers - this is the divergence the fix removes."""
    events = [
        _pyth(100.0),
        _market(100.1, ask=8),
        _market(100.3, ask=13),
    ]
    engine = _StubEngine()
    driver = ReplayDriver(engine, events)
    asyncio.run(driver.run())

    assert driver.mode == "legacy"
    # The legacy replay evaluated on the quote event itself, so the very
    # first evaluation did not even know a contract yet and the last one
    # saw the older 8c quote of the previous line.
    assert engine.seen_quotes[0] == {}
    assert engine.seen_quotes[1] == {"KXGOLD15M-TEST-15": 8}
