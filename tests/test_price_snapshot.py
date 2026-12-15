"""
The tick marker has to carry the prices the decision was made on.

The recorder samples the Pyth feed to one tick per second, while the feed
itself pushes up to twenty ticks per second and runs about a second ahead
of the bot's clock.  A replay that rebuilds the price path from the file
therefore decides on prices that are up to a second older than the ones
the live bot used - enough to move an alert one tick later.

So the live run freezes the prices of a pass before it evaluates the
setups and writes them into the tick marker.  These tests pin that
contract: the marker carries the prices, the replay puts them back, and
a marker without them is counted as a fidelity problem.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

from conftest import series_from

from k15m.engine import Engine
from k15m.logbook import Logbook
from k15m.replay import ReplayDriver, Recorder, load_events
from k15m.settings_store import SettingsStore


class FakeTelegram:
    def __init__(self) -> None:
        self.messages = []

    async def send(self, text: str, chat_id=None) -> bool:
        self.messages.append(text)
        return True


def _engine(tmp_path, config, series, contract=None):
    return Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=FakeTelegram(),
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": contract} if contract is not None else {},
        series={"gold": series},
    )


# A price path that is too quiet to fire any setup - the tests below are
# about the prices, not about the alerts.
def _quiet_series(now):
    return series_from(
        [
            (now - 120, 2645.0),
            (now - 60, 2649.0),
            (now - 45, 2649.2),
            (now, 2650.0),
        ]
    )


def _market_event(ts, contract):
    return {
        "ts": ts,
        "type": "market",
        "asset": "gold",
        "ticker": contract.ticker,
        "target_price": contract.target_price,
        "yes_bid": contract.yes_bid,
        "yes_ask": contract.yes_ask,
        "no_bid": contract.no_bid,
        "no_ask": contract.no_ask,
        "open_time": contract.open_time,
        "close_time": contract.close_time,
        "volume": contract.volume,
    }


# ============================================================ the live side
def test_the_engine_reports_the_prices_of_the_pass(tmp_path, config, contract):
    now = 1500.0
    engine = _engine(tmp_path, config, _quiet_series(now), contract)
    asyncio.run(engine.tick(now))

    snapshot = engine.price_snapshot()
    # The windows the setups measure: 45 s for the momentum setup,
    # 60 s for the dip setup.
    assert snapshot["w"] == [45.0, 60.0]

    row = snapshot["px"]["gold"]
    assert len(row) == 5
    assert row[0] == 2650.0     # the price the setup saw
    assert row[1] == now       # the time that price was published
    assert row[2] == 2650.0     # the price the move is measured from
    assert row[3] == 2649.2     # the price at the start of the 45 s window
    assert row[4] == 2649.0     # the price at the start of the 60 s window


def test_the_engine_freezes_the_prices_it_decides_on(tmp_path, config, contract):
    now = 1500.0
    series = _quiet_series(now)
    engine = _engine(tmp_path, config, series, contract)
    asyncio.run(engine.tick(now))

    # The series itself carries the frozen values, so a price that arrives
    # in the middle of a pass can no longer change the decision half way
    # through it.
    assert series.last_price() == 2650.0
    assert series.pct_change(60.0, now) == (2650.0 - 2649.0) / 2649.0 * 100.0
    assert series.pct_change(45.0, now) == (2650.0 - 2649.2) / 2649.2 * 100.0


def test_the_engine_can_be_told_not_to_freeze(tmp_path, config, contract):
    """A replay gets the prices from the marker - it must not freeze its own."""
    now = 1500.0
    engine = _engine(tmp_path, config, _quiet_series(now), contract)
    engine.freeze_prices = False
    asyncio.run(engine.tick(now))

    assert engine.price_snapshot()["px"] == {}


def test_the_engine_reports_the_window_lows_when_a_setup_needs_them(
    tmp_path, config, contract
):
    """The bounce off the low of a window needs the bottom, not just the ends."""
    now = 1500.0
    cfg = config.setup_cfg("gold", "dip")
    cfg["min_bounce_from_low"] = True
    config.raw["assets"]["gold"]["setups"]["dip"] = cfg

    series = _quiet_series(now)
    engine = _engine(tmp_path, config, series, contract)
    asyncio.run(engine.tick(now))

    lows = engine.price_snapshot()["lo"]["gold"]
    assert "60.0" in lows
    # The lowest point of the last 60 seconds - the one at 2645.0 is
    # outside the window.
    assert lows["60.0"][0] == 2649.0
    assert lows["60.0"][1] == now - 60


# =========================================================== the replay side
def test_the_replay_decides_on_the_prices_of_the_live_run(tmp_path, config, contract):
    now = 1500.0
    live = _quiet_series(now)
    engine = _engine(tmp_path, config, live, contract)
    asyncio.run(engine.tick(now))
    snapshot = engine.price_snapshot()

    # The recording only holds the one-second sample, and the sample of
    # the last second is stale - the live bot had a fresher price.
    sampled = series_from(
        [
            (now - 120, 2600.0),
            (now - 60, 2600.0),
            (now - 45, 2600.0),
            (now - 1, 2600.0),
        ]
    )
    replay_engine = _engine(tmp_path, config, sampled, contract)
    event = {"ts": now, "type": "tick", "eval_ts": now}
    event.update(snapshot)
    driver = ReplayDriver(replay_engine, [event])
    asyncio.run(driver.run())

    replayed = replay_engine.series["gold"]
    assert driver.ticks_without_prices == 0
    assert driver.malformed_prices == 0
    # The price of the live run, not the one the sample happened to hold.
    assert replayed.last_price() == 2650.0
    # And the same move, down to the last digit.
    assert replayed.pct_change(60.0, now) == live.pct_change(60.0, now)
    assert replayed.pct_change(45.0, now) == live.pct_change(45.0, now)


def test_the_replay_fires_the_same_alert_as_the_live_run(tmp_path, config, contract):
    """
    The end-to-end promise: the same alert, at the same price.

    The sampled series on its own would never reach the bounce the live
    run saw - only the pinned prices of the tick marker do.
    """
    now = 1500.0
    live_series = series_from(
        [
            (now - 120, 2645.0),
            (now - 60, 2644.0),
            (now, 2648.0),
        ]
    )
    live_engine = _engine(tmp_path, config, live_series, contract)
    live_fired = asyncio.run(live_engine.tick(now))
    assert len(live_fired) == 1
    assert live_fired[0].setup == "dip"
    snapshot = live_engine.price_snapshot()

    sampled = series_from(
        [
            (now - 120, 2645.0),
            (now - 60, 2647.9),
            (now - 1, 2648.0),
        ]
    )
    replay_engine = _engine(tmp_path, config, sampled)
    events = [
        _market_event(now - 1, contract),
        {"ts": now, "type": "tick", "eval_ts": now, **snapshot},
    ]
    driver = ReplayDriver(replay_engine, events)
    replay_fired = asyncio.run(driver.run())

    assert driver.ticks_without_prices == 0
    assert driver.malformed_prices == 0
    assert len(replay_fired) == 1
    assert replay_fired[0].setup == live_fired[0].setup
    assert replay_fired[0].asset == live_fired[0].asset
    assert replay_fired[0].direction == live_fired[0].direction
    assert replay_fired[0].entry_ask == live_fired[0].entry_ask
    assert replay_fired[0].price_at_alert == live_fired[0].price_at_alert
    assert replay_fired[0].target_price == live_fired[0].target_price


def test_the_replayed_alert_keeps_the_microsecond_of_the_live_pass(
    tmp_path, config, contract
):
    """
    The clock of the marker is the clock of the replay.

    The live run stamped the alert at the microsecond it evaluated; the
    replay has to stamp it at the same microsecond, not at a rounded one.
    """
    now = 1797303349.999021
    # The contract of the fixture is anchored to a small timestamp - move it
    # to the same clock as the pass, with the same time left as the other
    # tests (400 s).
    contract = replace(contract, open_time=now - 500, close_time=now + 400)
    live_series = series_from(
        [
            (now - 120, 2645.0),
            (now - 60, 2644.0),
            (now, 2648.0),
        ]
    )
    live_engine = _engine(tmp_path, config, live_series, contract)
    live_fired = asyncio.run(live_engine.tick(now))
    assert len(live_fired) == 1
    snapshot = live_engine.price_snapshot()

    # Write the pass the way the live loop writes it and read it back.
    record = tmp_path / "session.jsonl"
    recorder = Recorder(record)
    recorder.market("gold", contract)
    recorder.tick(now, snapshot)
    recorder.close()
    events = load_events(record)
    assert events[-1]["eval_ts"] == now

    sampled = series_from(
        [
            (now - 120, 2645.0),
            (now - 60, 2647.9),
            (now - 1, 2648.0),
        ]
    )
    replay_engine = _engine(tmp_path, config, sampled, contract)
    driver = ReplayDriver(replay_engine, events)
    replay_fired = asyncio.run(driver.run())

    assert len(replay_fired) == 1
    # The minutes left are computed from the clock of the pass - with a
    # rounded clock they would differ in the seventh decimal.
    assert replay_fired[0].minutes_left == live_fired[0].minutes_left
    assert replay_fired[0].price_at_alert == live_fired[0].price_at_alert


def test_an_old_recording_without_prices_would_not_fire_that_alert(
    tmp_path, config, contract
):
    """The same session recorded before the prices were written down."""
    now = 1500.0
    live_series = series_from(
        [
            (now - 120, 2645.0),
            (now - 60, 2644.0),
            (now, 2648.0),
        ]
    )
    live_engine = _engine(tmp_path, config, live_series, contract)
    asyncio.run(live_engine.tick(now))

    sampled = series_from(
        [
            (now - 120, 2645.0),
            (now - 60, 2647.9),
            (now - 1, 2648.0),
        ]
    )
    replay_engine = _engine(tmp_path, config, sampled)
    events = [
        _market_event(now - 1, contract),
        {"ts": now, "type": "tick", "eval_ts": now},
    ]
    driver = ReplayDriver(replay_engine, events)
    replay_fired = asyncio.run(driver.run())

    # Without the prices the replay decides on the sample and misses the
    # alert - and it says so.
    assert driver.ticks_without_prices == 1
    assert replay_fired == []


def test_the_replay_does_not_freeze_its_own_prices(tmp_path, config, contract):
    now = 1500.0
    engine = _engine(tmp_path, config, _quiet_series(now), contract)
    driver = ReplayDriver(engine, [{"ts": now, "type": "tick", "eval_ts": now}])
    asyncio.run(driver.run())

    assert engine.freeze_prices is False
    assert engine.price_snapshot()["px"] == {}


def test_a_tick_without_prices_is_counted(tmp_path, config, contract):
    """An old recording has no prices - the replay has to say so."""
    now = 1500.0
    engine = _engine(tmp_path, config, _quiet_series(now), contract)
    driver = ReplayDriver(engine, [{"ts": now, "type": "tick", "eval_ts": now}])
    asyncio.run(driver.run())

    assert driver.ticks_without_prices == 1
    assert driver.malformed_prices == 0


def test_a_damaged_payload_is_counted(tmp_path, config, contract):
    now = 1500.0
    engine = _engine(tmp_path, config, _quiet_series(now), contract)
    events = [
        {
            "ts": now,
            "type": "tick",
            "eval_ts": now,
            "w": [45.0, 60.0],
            # too short: the row has to hold the price, its time, the
            # current price and one past price per window
            "px": {"gold": [2650.0, now]},
        },
        {
            "ts": now + 1,
            "type": "tick",
            "eval_ts": now + 1,
            "w": [45.0, 60.0],
            "px": {"gold": ["not-a-number", now, 2650.0, 2649.2, 2649.0]},
        },
    ]
    driver = ReplayDriver(engine, events)
    asyncio.run(driver.run())

    assert driver.malformed_prices == 2
    assert driver.ticks_without_prices == 0
