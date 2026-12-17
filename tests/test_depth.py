"""The depth of the book (P0-1).

The journal of the bot holds the top of the book but not the size behind a
price, so a take profit is booked from the target price and nothing can say
afterwards whether one contract could have been filled at it.

These tests cover the three things that matter:

* the order book is parsed the way Kalshi answers it (fixed point strings,
  sizes in contracts, the ask of one side being the bid of the other);
* the capture never gets in the way of an alert - the alert is sent and
  journalled first, the depth follows in the background;
* the read-only guard still refuses every trading endpoint.  Only the market
  data endpoint ``GET /markets/{ticker}/orderbook`` is let through.
"""

from __future__ import annotations

import asyncio
import csv
import time
from decimal import Decimal

import pytest
from conftest import series_from

from k15m.depth import (
    DEPTH_COLUMNS,
    DepthIndex,
    DepthRecorder,
    parse_orderbook,
    row_ts,
)
from k15m.engine import Engine
from k15m.kalshi import Contract, ReadOnlyViolation, _assert_read_only
from k15m.logbook import HEADERS, Logbook
from k15m.settings_store import SettingsStore
from k15m.setups import Candidate


# ----------------------------------------------------------------- the payload

def _payload() -> dict:
    """One order book answer, the way the API sends it."""
    return {
        "orderbook_fp": {
            # The YES bids: the best one is 0.1300 with 10256.88 contracts.
            "yes_dollars": [
                ["0.1000", "5000.0000"],
                ["0.1200", "2000.0000"],
                ["0.1300", "10256.8800"],
            ],
            # The NO bids: the best one is 0.8800 with 4021 contracts.
            "no_dollars": [
                ["0.8600", "111.1100"],
                ["0.8700", "222.2200"],
                ["0.8800", "4021.0000"],
            ],
        }
    }


def test_the_prices_and_the_sizes_are_read_out_of_the_book():
    snapshot = parse_orderbook(_payload(), ticker="KXTEST", ts=1000.0)
    assert snapshot is not None
    # The best bid of each side, in cents.
    assert snapshot.yes_bid_cents == 13
    assert snapshot.no_bid_cents == 88
    # The ask of one side is the bid of the other.
    assert snapshot.yes_ask_cents == 100 - 88
    assert snapshot.no_ask_cents == 100 - 13


def test_the_prices_keep_the_sub_cent_tick_of_the_market():
    """
    The markets this bot trades have a 0.1c step, so a price that is rounded
    to a whole cent can be wrong by half a cent - and half a cent is enough
    to turn a "fillable" exit into "not fillable".
    """
    payload = {
        "orderbook_fp": {
            "yes_dollars": [["0.1260", "10.00"]],
            "no_dollars": [["0.8740", "12.50"]],
        }
    }
    snapshot = parse_orderbook(payload, ticker="KXTEST", ts=1000.0)
    assert snapshot is not None
    assert snapshot.yes_bid_cents == Decimal("12.60")
    assert snapshot.no_bid_cents == Decimal("87.40")
    # The ask of one side is the bid of the other - in cents, not in dollars.
    assert snapshot.yes_ask_cents == Decimal("12.60")
    assert snapshot.no_ask_cents == Decimal("87.40")
    # A price of 12.6c is not 12c.
    assert snapshot.yes_bid_cents != 12


def test_the_size_is_a_number_of_contracts_and_not_of_dollars():
    snapshot = parse_orderbook(_payload(), ticker="KXTEST", ts=1000.0)
    assert snapshot is not None
    # The size behind the best YES bid.
    assert snapshot.yes_bid_size == Decimal("10256.88")
    assert str(snapshot.yes_bid_size.normalize()) == "10256.88"
    # The liquidity behind the YES ask is the NO bid.
    assert snapshot.yes_ask_size == snapshot.no_bid_size == Decimal("4021")


def test_the_depth_of_the_best_levels_is_summed_up():
    snapshot = parse_orderbook(_payload(), ticker="KXTEST", ts=1000.0)
    assert snapshot is not None
    # The three best YES bids: 10256.88 + 2000 + 5000.
    assert snapshot.yes_bid_depth3 == Decimal("17256.88")
    # The three best NO bids: 4021 + 222.22 + 111.11.
    assert snapshot.no_bid_depth3 == Decimal("4354.33")
    assert snapshot.yes_levels == 3
    assert snapshot.no_levels == 3


def test_a_book_without_levels_is_no_measurement():
    assert parse_orderbook({}, ticker="KXTEST") is None
    assert parse_orderbook({"orderbook_fp": {"yes_dollars": [], "no_dollars": []}}) is None
    # A broken level is skipped, not guessed.
    payload = {"orderbook_fp": {"yes_dollars": [["0.1000", "abc"]], "no_dollars": []}}
    assert parse_orderbook(payload, ticker="KXTEST") is None


def test_the_exit_and_the_entry_use_the_right_side_of_the_book():
    snapshot = parse_orderbook(_payload(), ticker="KXTEST", ts=1000.0)
    assert snapshot is not None
    # A long YES is sold into the YES bid ...
    assert snapshot.exit_sample("YES")["price_cents"] == 13
    # ... and bought from the YES ask, which is the NO bid.
    assert snapshot.entry_sample("YES")["price_cents"] == 12
    # A long NO is sold into the NO bid and bought from the NO ask.
    assert snapshot.exit_sample("NO")["price_cents"] == 88
    assert snapshot.entry_sample("NO")["price_cents"] == 87


# ----------------------------------------------------------------- the writer

def test_the_recorder_writes_the_header_once_and_appends(tmp_path):
    path = tmp_path / "logs" / "depth.csv"
    recorder = DepthRecorder(path)
    snapshot = parse_orderbook(_payload(), ticker="KXTEST", ts=1000.0)

    assert recorder.record(snapshot, event="entry", asset="gold", direction="YES") is True
    assert recorder.record(snapshot, event="exit", asset="gold", direction="YES") is True

    with path.open("r", newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2
    assert rows[0]["event"] == "entry"
    assert rows[1]["event"] == "exit"
    assert rows[0]["yes_bid_cents"] == "13.00"
    assert rows[0]["yes_bid_size"] == "10256.88"
    # The header is written once, not once per row.
    with path.open("r", encoding="utf-8") as fh:
        assert fh.read().count("ts_iso,ticker") == 1


def test_a_recorder_that_is_off_writes_nothing(tmp_path):
    path = tmp_path / "depth.csv"
    recorder = DepthRecorder(path, enabled=False)
    snapshot = parse_orderbook(_payload(), ticker="KXTEST", ts=1000.0)
    assert recorder.record(snapshot, event="entry") is False
    assert not path.exists()


# ------------------------------------------------------- the two time stamps

def test_the_sample_says_when_the_book_was_read_and_not_only_when_the_event_was():
    """
    The lookup is a HTTP round trip: the book is read some seconds *after* the
    alert.  A row that only carries the time of the event would attach the
    prices of the sampling moment to the moment of the alert, and a reader
    could not tell the two apart.
    """
    event_ts = 1000.0
    sampled_ts = 1003.5
    snapshot = parse_orderbook(
        _payload(), ticker="KXTEST", ts=event_ts, sampled_ts=sampled_ts
    )
    assert snapshot is not None
    row = snapshot.row(event="entry", asset="gold", direction="YES")
    # The event time is unchanged: it is what the alert is matched by.
    assert row["ts_iso"] == time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(event_ts))
    # The sampling time is the moment the prices belong to.
    assert row["sampled_ts_iso"] == time.strftime(
        "%Y-%m-%dT%H:%M:%S", time.localtime(sampled_ts)
    )
    # And the delay between the two is written down, not guessed.
    assert row["sample_delay_s"] == "3.500"


def test_a_sample_without_a_sampling_time_falls_back_to_the_event_time():
    snapshot = parse_orderbook(_payload(), ticker="KXTEST", ts=1000.0)
    assert snapshot is not None
    row = snapshot.row(event="entry")
    assert row["sampled_ts_iso"] == row["ts_iso"]
    assert row["sample_delay_s"] == "0.000"


def test_the_new_columns_are_appended_at_the_end_of_the_sidecar():
    """
    A column that is added in the middle would move every value of the old
    rows into another column: an old reader would read the size of the YES bid
    as the depth of three levels.
    """
    assert DEPTH_COLUMNS[-2:] == ("sampled_ts_iso", "sample_delay_s")
    # The old columns keep their places.
    assert DEPTH_COLUMNS[:20] == (
        "ts_iso",
        "ticker",
        "asset",
        "event",
        "direction",
        "source",
        "yes_bid_cents",
        "yes_bid_size",
        "yes_bid_depth3",
        "yes_ask_cents",
        "yes_ask_size",
        "yes_ask_depth3",
        "no_bid_cents",
        "no_bid_size",
        "no_bid_depth3",
        "no_ask_cents",
        "no_ask_size",
        "no_ask_depth3",
        "yes_levels",
        "no_levels",
    )


def test_a_recorder_refuses_to_write_into_a_file_of_an_older_build(tmp_path):
    """
    A file whose header is shorter would read every row in the wrong columns.
    The recorder writes nothing into it instead of writing wrong numbers.
    """
    path = tmp_path / "depth.csv"
    path.write_text(
        "ts_iso,ticker,asset,event,direction,source,yes_bid_cents\n"
        "2026-12-17T11:52:48,KXTEST,gold,entry,YES,rest_orderbook,13.00\n",
        encoding="utf-8",
    )
    recorder = DepthRecorder(path)
    snapshot = parse_orderbook(_payload(), ticker="KXTEST", ts=1000.0)
    assert recorder.record(snapshot, event="entry") is False
    # The file is untouched: the old row is still there and nothing was added.
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("ts_iso,ticker,asset,event")
    assert recorder.errors == 1


# ------------------------------------------------------------- the read guard

def test_the_order_book_may_be_read_but_the_trading_endpoints_may_not():
    _assert_read_only("/markets/KXGOLD15M-26DEC091200-15/orderbook")
    for path in (
        "/orders",
        "/portfolio/orders",
        "/portfolio/positions",
        "/cancel",
        "/fcm/subscriptions",
        "/create_batch",
        "/markets/KX/orderbook/extra",
    ):
        with pytest.raises(ReadOnlyViolation):
            _assert_read_only(path)


# ---------------------------------------------------------------- the engine

class FakeTelegram:
    def __init__(self) -> None:
        self.messages = []

    async def send(self, text: str, chat_id=None) -> bool:
        self.messages.append(text)
        return True


class SlowOrderBook:
    """An order book client that is slower than the alert."""

    def __init__(self, delay: float = 0.3) -> None:
        self.delay = delay
        self.calls = []

    async def get_orderbook(self, ticker: str, timeout: float = 5.0) -> dict:
        self.calls.append(ticker)
        await asyncio.sleep(self.delay)
        return _payload()


def _contract(asset: str = "gold") -> Contract:
    return Contract(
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


def _only_gold(config) -> None:
    for name in list(config.raw["assets"]):
        cfg = config.raw["assets"][name]
        for setup in ("dip", "momentum", "fade"):
            cfg["setups"].setdefault(setup, {})["enabled"] = setup == "dip" and name == "gold"
        cfg["enabled"] = name == "gold"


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
            reasons=["fake"],
        )

    monkeypatch.setattr("k15m.engine.EVALUATORS", {"dip": evaluate})


def _journal_rows(tmp_path):
    from k15m.report import read_rows

    return read_rows(tmp_path / "alerts.csv")


def test_the_alert_does_not_wait_for_the_depth(config, tmp_path, monkeypatch):
    """
    The alert is sent and journalled first; the depth follows in the
    background.  A slow order book must not hold up an alert.
    """
    _only_gold(config)
    _evaluator(monkeypatch)
    depth_path = tmp_path / "depth.csv"
    client = SlowOrderBook(delay=0.3)
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=FakeTelegram(),
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": _contract()},
        series={"gold": series_from([(1500.0, 2650.0)])},
        clock=lambda: 1500.0,
        kalshi_client=client,
        depth_recorder=DepthRecorder(depth_path),
    )

    async def _run() -> None:
        await engine.tick(1500.0)
        # The alert is out and the journal has the row ...
        assert len(engine.telegram.messages) == 1
        assert len(_journal_rows(tmp_path)) == 1
        # ... while the depth capture is still running.
        assert not depth_path.exists() or depth_path.stat().st_size == 0
        await engine.drain_depth_tasks()
        # Now the sample is there.
        assert depth_path.exists()
        with depth_path.open("r", newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        assert len(rows) == 1
        assert rows[0]["event"] == "entry"
        assert rows[0]["ticker"] == "KXGOLD15M-26DEC091200-15"
        assert rows[0]["yes_bid_cents"] == "13.00"

    asyncio.run(_run())


def test_the_engine_writes_down_when_the_book_was_read(config, tmp_path, monkeypatch):
    """
    The row of a live capture carries both times: the time of the alert and
    the time the book was really read.  A reader must be able to see that the
    prices belong to the later moment.
    """
    _only_gold(config)
    _evaluator(monkeypatch)
    depth_path = tmp_path / "depth.csv"
    # The book is read at 1503.5 - three and a half seconds after the alert.
    monkeypatch.setattr("k15m.engine.time.time", lambda: 1503.5)
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=FakeTelegram(),
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": _contract()},
        series={"gold": series_from([(1500.0, 2650.0)])},
        clock=lambda: 1500.0,
        kalshi_client=SlowOrderBook(delay=0.0),
        depth_recorder=DepthRecorder(depth_path),
    )

    async def _run() -> None:
        await engine.tick(1500.0)
        await engine.drain_depth_tasks()

    asyncio.run(_run())
    with depth_path.open("r", newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    row = rows[0]
    # Both stamps are there, and the delay between them is a number.
    assert row["ts_iso"] == time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(1500.0))
    assert row["sampled_ts_iso"] == time.strftime(
        "%Y-%m-%dT%H:%M:%S", time.localtime(1503.5)
    )
    assert row["sample_delay_s"] == "3.500"


def test_a_sidecar_of_an_older_build_is_moved_aside_on_the_start(tmp_path):
    """
    The capture has to keep working after an upgrade.  The old file is moved,
    not deleted - its samples are the only record of those books.
    """
    from k15m.main import _rotate_stale_depth_file

    path = tmp_path / "logs" / "depth.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "ts_iso,ticker,asset,event,direction,source,yes_bid_cents\n"
        "2026-12-17T11:52:48,KXTEST,gold,entry,YES,rest_orderbook,13.00\n",
        encoding="utf-8",
    )

    _rotate_stale_depth_file(str(path))

    # The old file is gone from the way ...
    assert not path.exists()
    # ... and its rows are kept in the archive.
    moved = list((tmp_path / "logs" / "archive").glob("depth-through-*.csv"))
    assert len(moved) == 1
    assert "13.00" in moved[0].read_text(encoding="utf-8")


def test_a_sidecar_of_this_build_is_left_alone(tmp_path):
    from k15m.main import _rotate_stale_depth_file
    from k15m.depth import DepthRecorder

    path = tmp_path / "logs" / "depth.csv"
    recorder = DepthRecorder(path)
    snapshot = parse_orderbook(_payload(), ticker="KXTEST", ts=1000.0)
    assert recorder.record(snapshot, event="entry") is True

    _rotate_stale_depth_file(str(path))

    assert path.exists()
    assert not (tmp_path / "logs" / "archive").exists()


def test_the_journal_keeps_its_columns(config, tmp_path, monkeypatch):
    """The depth goes into its own file - the journal keeps its 21 columns."""
    _only_gold(config)
    _evaluator(monkeypatch)
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=FakeTelegram(),
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": _contract()},
        series={"gold": series_from([(1500.0, 2650.0)])},
        clock=lambda: 1500.0,
        kalshi_client=SlowOrderBook(delay=0.0),
        depth_recorder=DepthRecorder(tmp_path / "depth.csv"),
    )

    async def _run() -> None:
        await engine.tick(1500.0)
        await engine.drain_depth_tasks()

    asyncio.run(_run())
    assert len(HEADERS) == 21
    assert not any("depth" in name for name in HEADERS)
    assert len(_journal_rows(tmp_path)) == 1


def test_without_a_recorder_nothing_is_captured(config, tmp_path, monkeypatch):
    """No recorder, no depth - the bot behaves exactly as before."""
    _only_gold(config)
    _evaluator(monkeypatch)
    client = SlowOrderBook(delay=0.0)
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=FakeTelegram(),
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": _contract()},
        series={"gold": series_from([(1500.0, 2650.0)])},
        clock=lambda: 1500.0,
        kalshi_client=client,
    )

    async def _run() -> None:
        await engine.tick(1500.0)
        await engine.drain_depth_tasks()

    asyncio.run(_run())
    assert client.calls == []
    assert len(_journal_rows(tmp_path)) == 1


# ------------------------------------------------------------- the sidecar

def _at(text: str) -> float:
    """A local time as a timestamp."""
    return time.mktime(time.strptime(text, "%Y-%m-%dT%H:%M:%S"))


def _depth_row(ts_iso: str, event: str, **fields) -> dict:
    """One row of the depth sidecar, as the recorder writes it."""
    row = {
        "ts_iso": ts_iso,
        "ticker": "KXTEST",
        "asset": "gold",
        "event": event,
        "direction": "yes",
        "source": "rest_orderbook",
        "yes_bid_cents": "13.00",
        "yes_bid_size": "10256.88",
        "yes_ask_cents": "12.00",
        "yes_ask_size": "4021",
        "no_bid_cents": "88.00",
        "no_bid_size": "4021",
        "no_ask_cents": "87.00",
        "no_ask_size": "10256.88",
        "yes_levels": "165",
        "no_levels": "114",
    }
    row.update(fields)
    return row


def test_the_entry_sample_is_the_one_that_was_taken_after_the_alert():
    """
    The capture is taken after the alert was written to the journal, so the
    sample of an alert lies *after* the alert - a lookup that only looked
    backwards would never find it.
    """
    index = DepthIndex([
        _depth_row("2026-12-17T10:00:03", "entry"),
        _depth_row("2026-12-17T10:05:00", "exit"),
    ])
    entry = index.entry_for("KXTEST", _at("2026-12-17T10:00:00"))
    assert entry is not None
    assert entry["ts_iso"] == "2026-12-17T10:00:03"


def test_an_alert_without_a_capture_has_no_entry_sample():
    """
    The sample of an earlier alert of the same ticker is a different book -
    it must not be used as the book of a later alert.
    """
    index = DepthIndex([_depth_row("2026-12-17T10:00:03", "entry")])
    assert index.entry_for("KXTEST", _at("2026-12-17T11:00:00")) is None


def test_a_ticker_that_is_alerted_twice_pairs_its_own_exit():
    """
    A ticker can be alerted more than once.  Each alert has its own entry
    sample and its own exit sample, and the exit of the first alert must not
    be paired with the second one.
    """
    index = DepthIndex([
        _depth_row("2026-12-17T10:00:03", "entry", yes_bid_cents="13.00"),
        _depth_row("2026-12-17T10:04:00", "exit", yes_bid_cents="36.00"),
        _depth_row("2026-12-17T11:00:02", "entry", yes_bid_cents="20.00"),
        _depth_row("2026-12-17T11:03:00", "exit", yes_bid_cents="41.00"),
    ])

    first = index.entry_for("KXTEST", _at("2026-12-17T10:00:00"))
    assert first is not None and first["yes_bid_cents"] == "13.00"
    first_exit = index.exit_for(
        "KXTEST", _at("2026-12-17T10:00:00"), after=row_ts(first)
    )
    assert first_exit is not None and first_exit["yes_bid_cents"] == "36.00"

    second = index.entry_for("KXTEST", _at("2026-12-17T11:00:00"))
    assert second is not None and second["yes_bid_cents"] == "20.00"
    second_exit = index.exit_for(
        "KXTEST", _at("2026-12-17T11:00:00"), after=row_ts(second)
    )
    assert second_exit is not None and second_exit["yes_bid_cents"] == "41.00"


def test_the_depth_index_finds_the_sample_of_the_entry_and_of_the_exit():
    rows = [
        {
            "ts_iso": "2026-12-17T10:00:00",
            "ticker": "KXTEST",
            "event": "entry",
            "yes_bid_cents": "13",
            "yes_bid_size": "10256.88",
            "yes_ask_cents": "12",
            "yes_ask_size": "4021",
            "no_bid_cents": "88",
            "no_bid_size": "4021",
            "no_ask_cents": "87",
            "no_ask_size": "10256.88",
        },
        {
            "ts_iso": "2026-12-17T10:05:00",
            "ticker": "KXTEST",
            "event": "exit",
            "yes_bid_cents": "36",
            "yes_bid_size": "500",
            "yes_ask_cents": "37",
            "yes_ask_size": "600",
            "no_bid_cents": "63",
            "no_bid_size": "600",
            "no_ask_cents": "64",
            "no_ask_size": "500",
        },
    ]
    index = DepthIndex(rows)
    entry = index.entry_for("KXTEST", None)
    exit_row = index.exit_for("KXTEST", None)
    assert entry is not None and entry["yes_bid_cents"] == "13"
    assert exit_row is not None and exit_row["yes_bid_cents"] == "36"


def test_the_depth_columns_are_appended_at_the_end_of_the_reconciliation():
    """The provenance and the depth columns come after the old ones."""
    from k15m.reconcile import compare_row

    row = {
        "alert_ts_iso": "2026-12-17T10:00:00",
        "asset": "gold",
        "setup": "dip",
        "ticker": "KXTEST",
        "direction": "yes",
        "entry_ask_cents": "10",
        "outcome": "tp",
        "tp_target_cents": "36",
        "odds_at_tp": "36",
        "pnl_cents": "26",
    }
    result = compare_row(row, {"status": "finalized", "result": "yes"})
    keys = list(result.keys())
    # The old columns are still in front, in their old order.
    assert keys[:4] == ["alert_ts_iso", "asset", "setup", "ticker"]
    # The depth columns are at the end.
    assert keys[-8:] == [
        "depth_entry_recorded",
        "depth_entry_price_cents",
        "depth_entry_size",
        "depth_exit_recorded",
        "depth_exit_price_cents",
        "depth_exit_size",
        "depth_fill_verdict",
        "depth_fill_note",
    ]
    # Without a depth sidecar the verdict cannot be given.
    assert result["depth_fill_verdict"] == "unknown"
    assert result["depth_exit_recorded"] == "no"


# ------------------------------------------------------- the reconciliation

def _journal_row(**fields) -> dict:
    """One journal row, as the bot writes it."""
    row = {
        "alert_ts_iso": "2026-12-17T10:00:00",
        "asset": "gold",
        "setup": "dip",
        "ticker": "KXTEST",
        "direction": "yes",
        "entry_ask_cents": "12",
        "outcome": "tp",
        "tp_target_cents": "36.00",
        "odds_at_tp": "36.00",
        "pnl_cents": "24",
    }
    row.update(fields)
    return row


def _reconciled(row: dict, rows: list) -> dict:
    from k15m.reconcile import compare_row

    return compare_row(row, {"status": "open"}, DepthIndex(rows))


def test_the_reconciliation_says_that_the_exit_was_fillable():
    """
    The point of the depth: was there size behind the price the exit was
    booked at?
    """
    rows = [
        _depth_row("2026-12-17T10:00:03", "entry"),
        _depth_row(
            "2026-12-17T10:05:00",
            "exit",
            yes_bid_cents="36.00",
            yes_bid_size="500",
        ),
    ]
    result = _reconciled(_journal_row(), rows)
    assert result["depth_entry_recorded"] == "yes"
    assert result["depth_entry_price_cents"] == Decimal("12.00")
    assert result["depth_exit_recorded"] == "yes"
    assert result["depth_exit_price_cents"] == Decimal("36.00")
    assert result["depth_exit_size"] == Decimal("500")
    assert result["depth_fill_verdict"] == "fillable"
    # A fill that was checked against the book is marked as such.
    assert result["depth_verified"] == "yes"


def test_the_reconciliation_says_that_the_exit_was_not_fillable():
    """There was not enough size behind the price of the exit."""
    rows = [
        _depth_row("2026-12-17T10:00:03", "entry"),
        _depth_row(
            "2026-12-17T10:05:00",
            "exit",
            yes_bid_cents="36.00",
            yes_bid_size="0.5",
        ),
    ]
    result = _reconciled(_journal_row(), rows)
    assert result["depth_fill_verdict"] == "not_fillable"
    assert result["depth_verified"] != "yes"


def test_the_reconciliation_keeps_the_sub_cent_tick_of_the_price():
    """
    The books of these markets have a 0.1c step.  A bid of 35.90c is not
    36c, and rounding it would turn a "not fillable" exit into a
    "fillable" one.
    """
    rows = [
        _depth_row("2026-12-17T10:00:03", "entry"),
        _depth_row(
            "2026-12-17T10:05:00",
            "exit",
            yes_bid_cents="35.90",
            yes_bid_size="500",
        ),
    ]
    result = _reconciled(_journal_row(tp_target_cents="36.00"), rows)
    assert result["depth_exit_price_cents"] == Decimal("35.90")
    assert result["depth_fill_verdict"] == "not_fillable"


def test_the_reconciliation_of_a_settled_contract_has_no_exit():
    """A contract that was settled at the expiry has no exit to fill."""
    rows = [_depth_row("2026-12-17T10:00:03", "entry")]
    result = _reconciled(
        _journal_row(outcome="win", tp_target_cents="", odds_at_tp=""),
        rows,
    )
    assert result["depth_entry_recorded"] == "yes"
    assert result["depth_exit_recorded"] == "no"
    assert result["depth_fill_verdict"] == "not_applicable"


def test_the_reconciliation_of_an_alert_without_a_depth_says_nothing():
    """
    An alert that was fired before the capture was switched on has no depth:
    the verdict stays "unknown" instead of being guessed.
    """
    result = _reconciled(_journal_row(), [])
    assert result["depth_entry_recorded"] == "no"
    assert result["depth_fill_verdict"] == "unknown"
