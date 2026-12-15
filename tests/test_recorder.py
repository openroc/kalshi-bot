"""
The recorder has to stay usable on a machine that runs for weeks.

A Pyth feed pushes up to 20 ticks/s and the evaluation loop runs every
second, so a naive recorder would write hundreds of MB per day.  These
tests pin the two rules that keep the file small:

* one price tick per asset and second,
* one market snapshot per quote change.
"""

from __future__ import annotations

import json

from k15m.replay import Recorder, load_events


def _lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_pyth_ticks_are_downsampled_to_one_per_second(tmp_path):
    path = tmp_path / "rec.jsonl"
    recorder = Recorder(path)
    # 20 ticks per second, like a fast Pyth feed.
    for i in range(200):
        recorder.pyth("gold", 1000.0 + i * 0.05, 2650.0 + i)
    recorder.close()

    events = [e for e in _lines(path) if e["type"] == "pyth"]
    # 200 ticks over 10 seconds -> at most one per second.
    assert len(events) <= 11
    assert len(events) >= 9


def test_pyth_downsampling_is_per_asset(tmp_path):
    path = tmp_path / "rec.jsonl"
    recorder = Recorder(path)
    recorder.pyth("gold", 1000.0, 2650.0)
    recorder.pyth("silver", 1000.0, 42.0)
    recorder.close()

    events = [e for e in _lines(path) if e["type"] == "pyth"]
    assert len(events) == 2
    assert {e["asset"] for e in events} == {"gold", "silver"}


def test_market_snapshot_is_written_only_when_the_quote_changes(tmp_path, contract):
    path = tmp_path / "rec.jsonl"
    recorder = Recorder(path)
    for _ in range(30):  # the loop runs every second, the quote never moves
        recorder.market("gold", contract)
    recorder.close()

    events = [e for e in _lines(path) if e["type"] == "market"]
    assert len(events) == 1


def test_market_snapshot_is_written_when_the_quote_moves(tmp_path, contract):
    path = tmp_path / "rec.jsonl"
    recorder = Recorder(path)
    recorder.market("gold", contract)
    contract.yes_ask = 12
    recorder.market("gold", contract)
    contract.no_ask = 90
    recorder.market("gold", contract)
    recorder.close()

    events = [e for e in _lines(path) if e["type"] == "market"]
    assert len(events) == 3
    assert [e["yes_ask"] for e in events] == [10, 12, 12]
    assert [e["no_ask"] for e in events] == [92, 92, 90]


def test_market_snapshot_carries_what_a_replay_needs(tmp_path, contract):
    path = tmp_path / "rec.jsonl"
    recorder = Recorder(path)
    recorder.market("gold", contract)
    recorder.close()

    event = _lines(path)[0]
    for field in ("ticker", "target_price", "yes_bid", "yes_ask", "no_bid", "no_ask",
                  "open_time", "close_time", "volume", "asset"):
        assert field in event, f"a replay cannot rebuild the quote without {field}"
    assert event["target_price"] == 2651.0
    assert event["yes_ask"] == 10


def test_the_recorded_file_stays_readable(tmp_path, contract):
    path = tmp_path / "rec.jsonl"
    recorder = Recorder(path)
    recorder.pyth("gold", 1000.0, 2650.0)
    recorder.market("gold", contract)
    recorder.close()

    events = load_events(path)
    assert [e["type"] for e in events] == ["pyth", "market"]


def test_tick_marker_keeps_the_evaluation_time(tmp_path):
    path = tmp_path / "rec.jsonl"
    recorder = Recorder(path)
    recorder.tick(1234.5)
    recorder.close()

    event = _lines(path)[0]
    assert event["type"] == "tick"
    # The live loop evaluates with the timestamp it captured at the top of
    # the pass - the replay has to use exactly that one.
    assert event["eval_ts"] == 1234.5


def test_the_tick_marker_keeps_the_microsecond_of_the_live_pass(tmp_path):
    """The replay runs on this clock - it may not be rounded to milliseconds."""
    path = tmp_path / "rec.jsonl"
    recorder = Recorder(path)
    recorder.tick(1797303349.999021)
    recorder.close()

    event = _lines(path)[0]
    # Rounding to milliseconds would move the replayed "now" up to half a
    # millisecond away from the live "now": the alert would be stamped off
    # and the log throttle could fire on another pass than it did live.
    assert event["eval_ts"] == 1797303349.999021


def test_the_tick_marker_keeps_the_exact_clock_of_the_live_pass(tmp_path):
    """
    Rounding the clock to microseconds still loses a rounding step.

    A float has about 240 ns of resolution at this magnitude, so the
    timestamp of the pass survives the recording unchanged - and the
    replayed alert is stamped at the very moment the live one was.
    """
    path = tmp_path / "rec.jsonl"
    recorder = Recorder(path)
    now = 1797305048.4802332
    recorder.tick(now)
    recorder.close()

    event = _lines(path)[0]
    assert event["eval_ts"] == now
    # Rounded to microseconds this clock would be off by one rounding step,
    # which is exactly the difference the journal comparison would show.
    assert event["eval_ts"] != round(now, 6)


def test_the_tick_marker_of_a_pass_sorts_after_the_quotes_of_that_pass(tmp_path, contract):
    """
    The replay sorts the file by ``ts``.

    The quotes of a pass are written before its tick marker, so the marker
    has to sort after them - otherwise the replay would evaluate the pass
    before it applied the quotes of that pass.
    """
    path = tmp_path / "rec.jsonl"
    recorder = Recorder(path)
    recorder.market("gold", contract)
    recorder.tick(1234.5)
    recorder.close()

    events = load_events(path)
    assert [e["type"] for e in events] == ["market", "tick"]


def test_the_decision_lines_are_on_disk_right_away(tmp_path, contract):
    """
    A flush every hundred lines leaves the last minute in the buffer.

    The pass where an alert fired can be in there, and a recording that
    stops right after an alert would not replay it.
    """
    path = tmp_path / "rec.jsonl"
    recorder = Recorder(path)
    recorder.market("gold", contract)
    recorder.tick(1234.5)
    # No close() here: the lines have to be in the file already.
    text = path.read_text(encoding="utf-8")
    assert '"type":"market"' in text
    assert '"type":"tick"' in text


def test_the_tick_marker_carries_the_prices_of_the_pass(tmp_path):
    path = tmp_path / "rec.jsonl"
    recorder = Recorder(path)
    recorder.tick(
        1234.5,
        {
            "w": [45.0, 60.0],
            "px": {"gold": [2650.5, 1234.4, 2650.4, 2649.9, 2641.0]},
        },
    )
    recorder.close()

    event = _lines(path)[0]
    # The windows the setups measured and the prices they measured them
    # from - that is what makes the replay decide on the same numbers.
    assert event["w"] == [45.0, 60.0]
    row = event["px"]["gold"]
    assert row[0] == 2650.5     # the price the setup saw
    assert row[1] == 1234.4     # the time it was published
    assert row[2] == 2650.4     # the price the move is measured from
    assert row[3] == 2649.9     # the price at the start of the 45 s window
    assert row[4] == 2641.0     # the price at the start of the 60 s window


def test_a_tick_marker_without_prices_stays_without_prices(tmp_path):
    """An older recording must still replay - it is just less exact."""
    path = tmp_path / "rec.jsonl"
    recorder = Recorder(path)
    recorder.tick(1234.5)
    recorder.close()

    event = _lines(path)[0]
    assert event["type"] == "tick"
    assert "px" not in event


def test_pyth_event_keeps_the_publish_timestamp(tmp_path):
    path = tmp_path / "rec.jsonl"
    recorder = Recorder(path)
    recorder.pyth("gold", 1000.0, 2650.0)
    recorder.close()

    event = _lines(path)[0]
    assert event["price_ts"] == 1000.0
    # The line itself is stamped with the time it was written, which is
    # later than the moment the price was published.
    assert event["ts"] >= 1000.0


def test_the_tick_marker_comes_after_the_quotes_of_the_same_pass(tmp_path, contract):
    path = tmp_path / "rec.jsonl"
    recorder = Recorder(path)
    recorder.market("gold", contract)
    recorder.tick(1000.0)
    recorder.close()

    # The replay applies the quotes first and evaluates afterwards - that
    # is the order the live loop uses as well.
    assert [e["type"] for e in _lines(path)] == ["market", "tick"]
