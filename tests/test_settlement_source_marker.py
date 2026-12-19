"""
Tests for the settlement source of a journal row (P1-3).

The journal keeps its 21 columns, so the source of a settlement travels
inside the ``notes`` column as a ``src=`` token.  Two things have to hold:

* a row that carries the token is read from it, and
* a row that was written before the token existed (every row up to
  2026-12-19) is still read the way it always was.

The second half is the important one: the numbers of the baseline must not
move because of a new marker.
"""

from __future__ import annotations

import asyncio

import pytest

from k15m.config import Config
from k15m.engine import Engine
from k15m.logbook import (
    HEADERS,
    OFFICIAL_RESULT_NOTE,
    OFFICIAL_SETTLEMENT_MARKER,
    Logbook,
    parse_settlement_source,
    settlement_source_marker,
)
from k15m.report import settlement_source
from k15m.settings_store import SettingsStore


def _row(**kwargs):
    row = {key: "" for key in HEADERS}
    row.update({k: str(v) for k, v in kwargs.items()})
    return row


# ------------------------------------------------------------- the format
def test_the_journal_keeps_its_21_columns():
    """The source travels in the notes - the format of the file may not grow."""
    assert len(HEADERS) == 21
    assert not any("src" in name for name in HEADERS)
    assert "notes" in HEADERS


def test_the_marker_is_a_token_of_its_own():
    assert settlement_source_marker("official") == "src=official"
    assert settlement_source_marker("bot") == "src=bot"
    assert settlement_source_marker("tp_exit") == "src=tp_exit"
    # An unknown source is not written at all.
    assert settlement_source_marker("guess") == ""
    assert settlement_source_marker("") == ""


# ---------------------------------------------------------- the new notes
def test_the_new_marker_is_read():
    assert parse_settlement_source("price -0.2% vs target 1.0; src=official") == "official"
    assert parse_settlement_source("src=bot") == "bot"
    assert parse_settlement_source("src=tp_exit") == "tp_exit"


def test_the_new_marker_is_read_in_every_position():
    """The token is appended, but it is read wherever it stands."""
    assert parse_settlement_source("src=official; price -0.2%") == "official"
    assert parse_settlement_source("a; b; src=bot; c") == "bot"


def test_an_old_row_has_no_marker():
    """Every row that was written before 2026-12-19 has no token in it."""
    assert parse_settlement_source("price -0.244% vs target 1.0") == ""
    assert parse_settlement_source("") == ""
    assert parse_settlement_source(None) == ""


def test_a_sentence_that_mentions_src_is_not_a_marker():
    """Only the three known values count - a reason may talk about anything."""
    assert parse_settlement_source("the source src= of the price") == ""
    assert parse_settlement_source("src=maybe") == ""
    assert parse_settlement_source("src=") == ""


# -------------------------------------------------- the source of a row
def test_a_closed_row_is_read_from_its_marker():
    assert settlement_source(_row(outcome="win", notes="x; src=official")) == "official"
    assert settlement_source(_row(outcome="loss", notes="x; src=bot")) == "bot"


def test_an_old_row_is_still_read_the_old_way():
    """The marker does not change the reading of a row that has none."""
    assert settlement_source(
        _row(outcome="loss", notes=OFFICIAL_SETTLEMENT_MARKER + " 2026-12-13T17:35:50")
    ) == "official"
    assert settlement_source(
        _row(outcome="win", notes="price -0.2% vs target 1.0; " + OFFICIAL_RESULT_NOTE)
    ) == "official"
    assert settlement_source(_row(outcome="loss", notes="price -0.244% vs target 1.0")) == "bot"


def test_a_take_profit_stays_an_exit_with_a_marker():
    assert settlement_source(_row(outcome="tp", notes="x; src=tp_exit")) == "tp_exit"
    assert settlement_source(_row(outcome="tp", notes="x; src=official")) == "tp_exit"


def test_an_open_row_has_no_source_with_a_marker():
    assert settlement_source(_row(outcome="", notes="x; src=official")) == "none"


# ------------------------------------------------------------- the engine
class FakeTelegram:
    def __init__(self) -> None:
        self.messages = []

    async def send(self, text: str, chat_id=None) -> bool:
        self.messages.append(text)
        return True


class FakeKalshi:
    def __init__(self, market=None) -> None:
        self.market = market if market is not None else {}
        self.calls = 0

    async def get_market(self, ticker: str) -> dict:
        self.calls += 1
        return dict(self.market)


def _read_rows(path):
    import csv

    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_the_engine_writes_the_marker_of_an_official_settlement(config, tmp_path, monkeypatch):
    """A live alert booked from Kalshi's own result says where it came from."""
    from k15m.setups import Candidate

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
    for name in list(config.raw["assets"]):
        config.raw["assets"][name]["enabled"] = name == "gold"
        for setup in ("dip", "momentum", "fade"):
            config.raw["assets"][name]["setups"].setdefault(setup, {})["enabled"] = (
                setup == "dip" and name == "gold"
            )
    config.raw["settlement"]["use_official_result"] = True

    from k15m.kalshi import Contract
    from conftest import series_from

    now, close_time = 1500.0, 1900.0
    contract = Contract(
        ticker="KXGOLD15M-26DEC091200-15",
        event_ticker="KXGOLD15M-26DEC091200",
        series_ticker="KXGOLD15M",
        target_price=2651.0,
        open_time=close_time - 900.0,
        close_time=close_time,
        yes_bid=8,
        yes_ask=10,
        no_bid=90,
        no_ask=92,
        volume=500,
    )
    market = {
        "ticker": "KXGOLD15M-26DEC091200-15",
        "status": "finalized",
        "result": "yes",
        "expiration_value": "2651.50",
        "close_time": "2026-12-09T12:00:00Z",
        "settlement_ts": "2026-12-09T12:00:07Z",
    }
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=FakeTelegram(),
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": contract},
        series={"gold": series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])},
        kalshi_client=FakeKalshi(market),
        clock=lambda: now,
    )
    asyncio.run(engine.tick(now))
    asyncio.run(engine.check_open_alerts(1901.0))
    rows = _read_rows(engine.logbook.path)
    assert rows[0]["outcome"] == "win"
    assert "settled with the official Kalshi result" in rows[0]["notes"]
    assert parse_settlement_source(rows[0]["notes"]) == "official"
    assert settlement_source(rows[0]) == "official"
    # The row still has 21 columns.
    assert len(rows[0]) == 21


def test_the_engine_writes_the_marker_of_its_own_settlement(config, tmp_path, monkeypatch):
    """Without the switch the bot books its own reading - and says so."""
    from k15m.setups import Candidate

    # The switch is on in the shipped config since 2026-12-19 (P2-1); this
    # test is about the other branch, so it turns it off explicitly.
    config.raw["settlement"]["use_official_result"] = False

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
    for name in list(config.raw["assets"]):
        config.raw["assets"][name]["enabled"] = name == "gold"
        for setup in ("dip", "momentum", "fade"):
            config.raw["assets"][name]["setups"].setdefault(setup, {})["enabled"] = (
                setup == "dip" and name == "gold"
            )

    from k15m.kalshi import Contract
    from conftest import series_from

    now, close_time = 1500.0, 1900.0
    contract = Contract(
        ticker="KXGOLD15M-26DEC091200-15",
        event_ticker="KXGOLD15M-26DEC091200",
        series_ticker="KXGOLD15M",
        target_price=2651.0,
        open_time=close_time - 900.0,
        close_time=close_time,
        yes_bid=8,
        yes_ask=10,
        no_bid=90,
        no_ask=92,
        volume=500,
    )
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=FakeTelegram(),
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": contract},
        series={"gold": series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])},
        kalshi_client=FakeKalshi(),
        clock=lambda: now,
    )
    asyncio.run(engine.tick(now))
    asyncio.run(engine.check_open_alerts(1901.0))
    rows = _read_rows(engine.logbook.path)
    assert rows[0]["outcome"] == "loss"
    assert parse_settlement_source(rows[0]["notes"]) == "bot"
    assert settlement_source(rows[0]) == "bot"
