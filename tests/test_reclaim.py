"""
Tests for re-adopting the alerts a previous process left open.

A restart between the alert and its settlement used to leave the journal row
open forever.  The engine now claims those rows on startup: the official
Kalshi result is booked when the contract is over, and a still running
contract is watched again.
"""

from __future__ import annotations

import asyncio

from k15m.engine import Engine
from k15m.logbook import Logbook
from k15m.reclaim import (
    alert_fields,
    official_outcome,
    ticker_close_time,
    unsettled_rows,
)

XRP = "KXXRP15M-26DEC122115-15"
HYPE = "KXHYPE15M-26DEC121145-45"


class FakeKalshi:
    """A Kalshi client that only answers GET /markets/{ticker}."""

    def __init__(self, markets):
        self.markets = markets
        self.calls = []

    async def get_market(self, ticker):
        self.calls.append(ticker)
        market = self.markets.get(ticker)
        if market is None:
            raise RuntimeError("404 not found: " + ticker)
        return dict(market)


def _journal(tmp_path, rows=()):
    """A journal with the given rows (each row is a dict of journal fields)."""
    logbook = Logbook(tmp_path / "alerts.csv")
    for row in rows:
        logbook.add_alert(row)
    return logbook


def _row(**over):
    row = {
        "alert_ts": 1_000.0,
        "asset": "xrp",
        "setup": "fade",
        "ticker": XRP,
        "target_price": 0.782,
        "direction": "YES",
        "entry_ask_cents": 12,
        "max_entry_cents": 12,
        "tp_cents": 15,
        "tp_target_cents": 27,
        "price_at_alert": 0.7801,
        "minutes_left": 14.0,
        "odds_at_alert": 12,
        "notes": "price -0.244% vs target 0.782",
    }
    row.update(over)
    return row


def _engine(tmp_path, config, markets, rows=()):
    logbook = _journal(tmp_path, rows)
    client = FakeKalshi(markets)
    engine = Engine(
        config=config,
        logbook=logbook,
        kalshi_client=client,
        contracts={},
        series={},
    )
    return engine, logbook, client


def _read(logbook):
    with logbook.path.open("r", newline="", encoding="utf-8") as fh:
        import csv

        return list(csv.DictReader(fh))


# ----------------------------------------------------------------- helpers
def test_ticker_close_time_is_us_eastern():
    # 2026-12-12 11:45 ET and 21:15 ET.
    assert ticker_close_time(HYPE) == 1_797_093_900
    assert ticker_close_time(XRP) == 1_797_128_100


def test_ticker_close_time_of_a_broken_ticker():
    assert ticker_close_time("KXBTC15M-nonsense") is None
    assert ticker_close_time("") is None


def test_official_outcome_maps_the_result_to_a_pnl():
    assert official_outcome("yes", "YES", 12) == ("win", 88.0)
    assert official_outcome("no", "YES", 12) == ("loss", -12.0)
    assert official_outcome("yes", "NO", 12) == ("loss", -12.0)
    assert official_outcome("no", "NO", 12) == ("win", 88.0)
    assert official_outcome("", "YES", 12) is None
    assert official_outcome("yes", "YES", 0) == ("win", 100.0)


def test_unsettled_rows_skips_the_closed_ones(tmp_path):
    logbook = _journal(tmp_path, [
        _row(),
        _row(ticker="KXSOL15M-26DEC122115-15", outcome="tp", pnl_cents="15.0"),
        _row(ticker="KXBTC15M-26DEC122115-15", outcome="win", pnl_cents="88.0"),
    ])
    open_rows = unsettled_rows(logbook.path)
    assert len(open_rows) == 1
    assert open_rows[0]["ticker"] == XRP


def test_alert_fields_rebuilds_the_alert(tmp_path):
    logbook = _journal(tmp_path, [_row()])
    fields = alert_fields(_read(logbook)[0])
    assert fields["key"] == "xrp|fade|" + XRP
    assert fields["asset"] == "xrp"
    assert fields["setup"] == "fade"
    assert fields["direction"] == "YES"
    assert fields["entry_ask"] == 12
    assert fields["tp_cents"] == 15
    assert fields["tp_target"] == 27
    assert fields["target_price"] == 0.782
    assert fields["alerted_ts"] == 1_000.0
    assert fields["close_time"] == 1_797_128_100


# ------------------------------------------------------------------ engine
def test_claim_books_the_official_settlement(tmp_path, config):
    market = {
        "ticker": XRP,
        "status": "finalized",
        "result": "no",
        "close_time": 1_500.0,
        "yes_ask": 3,
        "no_ask": 97,
        "floor_strike": 0.782,
    }
    engine, logbook, client = _engine(tmp_path, config, {XRP: market}, [_row()])

    counts = asyncio.run(engine.claim_open_alerts(now=2_000.0))

    assert counts == {"settled": 1, "resumed": 0, "pending": 0}
    assert client.calls == [XRP]
    row = _read(logbook)[0]
    assert row["outcome"] == "loss"
    assert row["pnl_cents"] == "-12.0"
    # The settlement_price column holds the price the bot read itself - it
    # must stay empty for an official settlement.
    assert row["settlement_price"] == ""
    assert "official settlement backfilled" in row["notes"]
    assert row["notes"].startswith("price -0.244% vs target 0.782")
    assert engine._active == {}


def test_claim_resumes_an_alert_that_is_still_running(tmp_path, config):
    market = {
        "ticker": XRP,
        "status": "active",
        "close_time": 2_500.0,
        "yes_ask": 12,
        "no_ask": 88,
        "floor_strike": 0.782,
    }
    engine, logbook, _ = _engine(tmp_path, config, {XRP: market}, [_row()])

    counts = asyncio.run(engine.claim_open_alerts(now=2_000.0))

    assert counts == {"settled": 0, "resumed": 1, "pending": 0}
    alert = engine._active["xrp|fade|" + XRP]
    assert alert.claimed is True
    assert alert.entry_ask == 12
    assert alert.close_time == 2_500.0
    # The journal is not touched while the contract is still running.
    assert _read(logbook)[0]["outcome"] == ""
    # The alert already fired for this contract: never fire it twice.
    assert "xrp|fade|" + XRP in engine._fired_at


def test_claim_waits_for_kalshi_to_finalize(tmp_path, config):
    market = {
        "ticker": XRP,
        "status": "closed",
        "close_time": 1_500.0,
        "yes_ask": 50,
        "no_ask": 50,
    }
    engine, logbook, _ = _engine(tmp_path, config, {XRP: market}, [_row()])

    counts = asyncio.run(engine.claim_open_alerts(now=2_000.0))

    assert counts == {"settled": 0, "resumed": 0, "pending": 1}
    # Nothing is written: only a finalized market has a result.
    assert _read(logbook)[0]["outcome"] == ""
    assert engine._active == {}

    # As soon as Kalshi finalizes the market the row is booked.
    engine.kalshi_client.markets[XRP] = dict(market, status="finalized", result="no")
    counts = asyncio.run(engine.claim_open_alerts(now=2_100.0))
    assert counts == {"settled": 1, "resumed": 0, "pending": 0}
    assert _read(logbook)[0]["outcome"] == "loss"


def test_claim_is_idempotent(tmp_path, config):
    market = {
        "ticker": XRP,
        "status": "active",
        "close_time": 2_500.0,
        "yes_ask": 12,
        "no_ask": 88,
    }
    engine, logbook, client = _engine(tmp_path, config, {XRP: market}, [_row()])

    asyncio.run(engine.claim_open_alerts(now=2_000.0))
    asyncio.run(engine.claim_open_alerts(now=2_100.0))

    assert len(engine._active) == 1
    assert _read(logbook)[0]["outcome"] == ""


def test_claim_survives_an_unreachable_market(tmp_path, config):
    engine, logbook, _ = _engine(tmp_path, config, {}, [_row()])

    counts = asyncio.run(engine.claim_open_alerts(now=2_000.0))

    assert counts == {"settled": 0, "resumed": 0, "pending": 1}
    assert _read(logbook)[0]["outcome"] == ""


def test_a_claimed_alert_settles_with_the_official_result(tmp_path, config):
    market = {
        "ticker": XRP,
        "status": "active",
        "close_time": 2_500.0,
        "yes_ask": 12,
        "no_ask": 88,
    }
    engine, logbook, client = _engine(tmp_path, config, {XRP: market}, [_row()])
    asyncio.run(engine.claim_open_alerts(now=2_000.0))

    # The contract ends and Kalshi finalizes it.
    client.markets[XRP] = dict(market, status="finalized", result="yes")
    asyncio.run(engine.check_open_alerts(now=2_600.0))

    row = _read(logbook)[0]
    assert row["outcome"] == "win"
    assert row["pnl_cents"] == "88.0"
    assert row["settlement_price"] == ""
    assert engine._active == {}


def test_a_claimed_alert_waits_for_the_official_result(tmp_path, config):
    """A claimed alert is not settled with the bot's own price while Kalshi
    has not finalized the market yet."""
    market = {
        "ticker": XRP,
        "status": "active",
        "close_time": 2_500.0,
        "yes_ask": 12,
        "no_ask": 88,
    }
    engine, logbook, client = _engine(tmp_path, config, {XRP: market}, [_row()])
    asyncio.run(engine.claim_open_alerts(now=2_000.0))

    # The contract ends, but Kalshi has not finalized it yet.
    client.markets[XRP] = dict(market, status="closed", close_time=2_500.0)
    asyncio.run(engine.check_open_alerts(now=2_600.0))

    row = _read(logbook)[0]
    assert row["outcome"] == ""
    assert row["pnl_cents"] == ""
    assert row["settlement_price"] == ""
    # The alert is still under watch and gets another try.
    assert len(engine._active) == 1

    # Kalshi finalizes it -> the official result is booked.
    client.markets[XRP] = dict(market, status="finalized", result="no")
    asyncio.run(engine.check_open_alerts(now=2_700.0))
    row = _read(logbook)[0]
    assert row["outcome"] == "loss"
    assert row["pnl_cents"] == "-12.0"
    assert row["settlement_price"] == ""
    assert engine._active == {}


def test_a_claimed_alert_falls_back_after_the_grace_period(tmp_path, config):
    """When Kalshi never finalizes the market, the alert is settled with the
    bot's own price - and the journal says so."""
    from k15m.indicators import PriceSeries

    market = {
        "ticker": XRP,
        "status": "active",
        "close_time": 2_500.0,
        "yes_ask": 12,
        "no_ask": 88,
    }
    engine, logbook, client = _engine(tmp_path, config, {XRP: market}, [_row()])
    asyncio.run(engine.claim_open_alerts(now=2_000.0))

    series = PriceSeries()
    series.add(2_490.0, 0.5)     # below the target 0.782 -> the YES side loses
    engine.series["xrp"] = series
    client.markets[XRP] = dict(market, status="closed", close_time=2_500.0)

    # Still inside the grace period: nothing is written.
    asyncio.run(engine.check_open_alerts(now=2_600.0))
    assert _read(logbook)[0]["outcome"] == ""

    # The grace period is over: the bot settles it with its own price.
    asyncio.run(engine.check_open_alerts(now=3_200.0))
    row = _read(logbook)[0]
    assert row["outcome"] == "loss"
    assert row["pnl_cents"] == "-12.0"
    assert row["settlement_price"] == "0.5"
    assert "Kalshi had not finalized the market in time" in row["notes"]


# ------------------------------------------------- quote isolation
def _live_contract(**over):
    """The live contract of an asset, as the websocket feed keeps it."""
    from k15m.kalshi import Contract

    contract = Contract(
        ticker=XRP,
        series_ticker="KXXRP15M",
        close_time=2_500.0,
        yes_bid=29,
        yes_ask=30,
        no_bid=70,
        no_ask=71,
        last_price=30,
    )
    for name, value in over.items():
        setattr(contract, name, value)
    return contract


def test_the_rest_refresh_does_not_overwrite_the_live_quote(tmp_path, config):
    """
    A REST snapshot of a claimed alert must not touch the live contract.

    The websocket feed updates the live contract in place, and a REST
    snapshot of the claimed alert is older than that.  Writing the snapshot
    into the live contract would overwrite fresh prices with stale ones and
    break the take profit of the live alerts of that asset.
    """
    market = {
        "ticker": XRP,
        "status": "active",
        "close_time": 2_500.0,
        "yes_ask": 12,
        "no_ask": 88,
        "floor_strike": 0.782,
    }
    engine, logbook, client = _engine(tmp_path, config, {XRP: market}, [_row()])
    live = _live_contract()
    engine.set_contract("xrp", live)

    asyncio.run(engine.claim_open_alerts(now=2_000.0))

    # The claim must not replace the live contract of the ticker.
    assert engine._contract_by_ticker.get(XRP) is live
    # The claimed alert has its own copy of the contract.
    assert engine._claim_contracts[XRP] is not live

    # The main loop hands the live contract to the engine on every round.
    engine.set_contract("xrp", live)
    # The REST snapshot of the claimed alert moves.
    client.markets[XRP] = dict(market, yes_ask=40, no_ask=60)
    asyncio.run(engine.claim_open_alerts(now=2_100.0))

    # The live contract still carries the websocket prices ...
    assert live.yes_ask == 30
    assert live.no_ask == 71
    assert engine.contracts["xrp"] is live
    # ... and the claimed alert has its own, refreshed copy.
    assert engine._claim_contracts[XRP].yes_ask == 40


def test_a_claimed_alert_uses_the_live_quote_for_its_take_profit(tmp_path, config):
    """The take profit of a claimed alert is judged on the live quote."""
    market = {
        "ticker": XRP,
        "status": "active",
        "close_time": 2_500.0,
        "yes_ask": 10,     # the REST snapshot is below the take profit
        "no_ask": 90,
        "floor_strike": 0.782,
    }
    engine, logbook, client = _engine(tmp_path, config, {XRP: market}, [_row()])
    live = _live_contract()
    engine.set_contract("xrp", live)

    asyncio.run(engine.claim_open_alerts(now=2_000.0))
    asyncio.run(engine.check_open_alerts(now=2_100.0))

    row = _read(logbook)[0]
    # The take profit target is 27c; only the live quote (30c) reaches it.
    assert row["outcome"] == "tp"
    assert row["odds_at_tp"] == "30"
    assert float(row["pnl_cents"]) == 15.0


def test_a_claimed_alert_of_an_old_window_uses_its_own_copy(tmp_path, config):
    """A claimed alert of an earlier window is judged on its own copy."""
    market = {
        "ticker": XRP,
        "status": "active",
        "close_time": 2_500.0,
        "yes_ask": 12,
        "no_ask": 88,
        "floor_strike": 0.782,
    }
    engine, logbook, client = _engine(tmp_path, config, {XRP: market}, [_row()])
    # The asset has rolled over to the next window.
    from k15m.kalshi import Contract

    live = Contract(
        ticker="KXXRP15M-26DEC122300-15",
        series_ticker="KXXRP15M",
        close_time=9_000.0,
        yes_ask=55,
        no_ask=45,
    )
    engine.set_contract("xrp", live)

    asyncio.run(engine.claim_open_alerts(now=2_000.0))
    client.markets[XRP] = dict(market, yes_ask=40)
    asyncio.run(engine.claim_open_alerts(now=2_100.0))
    asyncio.run(engine.check_open_alerts(now=2_200.0))

    row = _read(logbook)[0]
    # The copy of the claimed alert reached the take profit target (27c) ...
    assert row["outcome"] == "tp"
    assert row["odds_at_tp"] == "40"
    # ... and the live contract of the next window was not used nor touched.
    assert live.yes_ask == 55


def test_the_refresh_does_not_touch_the_quotes_of_a_live_alert(tmp_path, config):
    """
    The journal row of an alert this process fired is open as well.

    The periodic claim refresh walks over those rows too, and it must not
    write the REST snapshot into the live contract: the websocket feed keeps
    that object up to date, and the take profit of the live alert is judged
    on those quotes.
    """
    market = {
        "ticker": XRP,
        "status": "active",
        "close_time": 2_500.0,
        "yes_ask": 40,
        "no_ask": 60,
        "floor_strike": 0.782,
    }
    engine, logbook, client = _engine(tmp_path, config, {XRP: market}, [_row()])
    live = _live_contract()
    engine.set_contract("xrp", live)

    # The alert this process fired (not re-adopted from the journal).
    from k15m.engine import ActiveAlert
    from k15m.reclaim import alert_fields

    fields = alert_fields(_read(logbook)[0], 2_500.0)
    engine._active[fields["key"]] = ActiveAlert(claimed=False, **fields)

    asyncio.run(engine.claim_open_alerts(now=2_000.0))

    # The live contract still carries the websocket quotes.
    assert live.yes_ask == 30
    assert live.no_ask == 71
    assert engine.contracts["xrp"] is live


def test_the_refresh_keeps_the_quotes_the_payload_does_not_carry(tmp_path, config):
    """A payload without a quote must not wipe the quote we already had."""
    market = {
        "ticker": XRP,
        "status": "active",
        "close_time": 2_500.0,
        "yes_bid": 11,
        "yes_ask": 12,
        "no_ask": 88,
        "floor_strike": 0.782,
    }
    engine, logbook, client = _engine(tmp_path, config, {XRP: market}, [_row()])

    asyncio.run(engine.claim_open_alerts(now=2_000.0))
    assert engine._claim_contracts[XRP].yes_bid == 11

    # A quote of zero means "no market here", not "a bid of nothing".
    client.markets[XRP] = dict(market, yes_bid=0, yes_ask=40)
    asyncio.run(engine.claim_open_alerts(now=2_100.0))

    assert engine._claim_contracts[XRP].yes_bid == 11
    assert engine._claim_contracts[XRP].yes_ask == 40


def test_the_refresh_keeps_a_certainty_price(tmp_path, config):
    """
    A market that trades at one dollar is 100c, not 1c.

    The REST snapshot of a claimed alert is read as a dollar price, so a
    certain market must not look like a worthless one - otherwise the take
    profit of the claim would be missed.
    """
    market = {
        "ticker": XRP,
        "status": "active",
        "close_time": 2_500.0,
        "yes_ask_dollars": "1.0000",
        "no_ask_dollars": "0.0000",
        "floor_strike": 0.782,
    }
    engine, logbook, client = _engine(tmp_path, config, {XRP: market}, [_row()])

    asyncio.run(engine.claim_open_alerts(now=2_000.0))

    assert engine._claim_contracts[XRP].yes_ask == 100
    assert engine._claim_contracts[XRP].no_ask is None

    # The take profit target is 27c - the certain market is far above it.
    asyncio.run(engine.check_open_alerts(now=2_100.0))
    row = _read(logbook)[0]
    assert row["outcome"] == "tp"
    assert row["odds_at_tp"] == "100"


def test_a_claimed_alert_does_not_take_the_wrong_contract(tmp_path, config):
    """A claimed alert of an old window must not be settled with today's contract."""
    from k15m.kalshi import Contract

    market = {
        "ticker": XRP,
        "status": "active",
        "close_time": 2_500.0,
        "yes_ask": 12,
        "no_ask": 88,
    }
    engine, logbook, _ = _engine(tmp_path, config, {XRP: market}, [_row()])
    # The asset has rolled over to the next window.
    engine.contracts["xrp"] = Contract(
        ticker="KXXRP15M-26DEC122300-15",
        close_time=9_000.0,
        yes_ask=40,
    )
    asyncio.run(engine.claim_open_alerts(now=2_000.0))
    asyncio.run(engine.check_open_alerts(now=2_100.0))

    # Still open: the current contract (which closes later) was not used.
    assert _read(logbook)[0]["outcome"] == ""
    assert engine._active["xrp|fade|" + XRP].close_time == 2_500.0
