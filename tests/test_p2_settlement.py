"""
P2-1: the exchange rules of a 15-minute Kalshi contract.

What is tested here:

* the rules themselves (``k15m/settlement.py``): the official reference
  price Kalshi settles a contract against, the delay of the settlement and
  the guard that keeps new alerts away from the close,
* the guard in the engine: no alert is advised when the contract closes
  too soon (Kalshi rejects such an order with ``MARKET_INACTIVE``),
* the optional booking of the official settlement: with
  ``settlement.use_official_result`` the bot waits for Kalshi to finalize
  the market and books its verdict instead of its own reading of the
  price.

The measured facts the rules are built on (Kalshi public API, 2026-12-17):

* ``expiration_value`` = 45055.84 on a finalized BTC contract - the price
  the contract was settled against (a string, not a number),
* ``settlement_ts`` = close + 7 s,
* ``floor_strike`` = the price at the open of the window - the strike the
  contract is settled against, not the settlement.
"""

from __future__ import annotations

import asyncio

import pytest
from conftest import series_from

from k15m.engine import ActiveAlert, Engine
from k15m.kalshi import Contract, parse_contract
from k15m.logbook import Logbook
from k15m.report import read_rows
from k15m.settings_store import SettingsStore
from k15m.settlement import (
    CONTRACT_WINDOW_S,
    close_guard_reason,
    exit_rejection_warning,
    official_reference_price,
    reference_note,
    rule_for_asset,
    rule_for_ticker,
    settlement_delay_s,
    window_problem,
)
from k15m.setups import Candidate

# The real payload of a finalized 15-minute contract (BTC, 2026-12-17).
FINALIZED_MARKET = {
    "ticker": "KXBTC15M-26DEC170030-30",
    "status": "finalized",
    "result": "yes",
    "expiration_value": "45055.84",
    "floor_strike": 44960.84,
    "close_time": "2026-12-17T05:30:00Z",
    "settlement_ts": "2026-12-17T05:30:07Z",
    "expected_expiration_time": "2026-12-17T05:35:00Z",
    "settlement_timer_seconds": 1,
}


# ------------------------------------------------------------ the rules
def test_the_official_reference_price_is_read_from_the_payload():
    """The settlement price Kalshi published (a string, not a number)."""
    assert official_reference_price(FINALIZED_MARKET) == 45055.84


def test_an_open_market_has_no_official_reference_price():
    """Before the close there is no settlement price - it does not exist yet."""
    open_market = {"ticker": "KXBTC15M-26DEC170045-45", "status": "active"}
    assert official_reference_price(open_market) is None
    assert official_reference_price({"expiration_value": ""}) is None
    assert official_reference_price(None) is None


def test_the_settlement_happens_seconds_after_the_close():
    """Measured on the 2026-12-17 contracts: close + 7 s."""
    assert settlement_delay_s(FINALIZED_MARKET) == 7.0


def test_the_crypto_series_settle_against_the_cf_benchmarks_rti():
    assert rule_for_asset("btc").official_reference == "CF Benchmarks RTI"
    assert rule_for_ticker("KXBTC15M-26DEC170030-30").key == "cf_benchmarks"


def test_the_metal_series_settle_against_a_pyth_index():
    assert rule_for_asset("gold").official_reference == "Pyth Metal.Index.1OZGOLD/USD"
    assert rule_for_asset("silver").official_reference == "Pyth Metal.Index.SILVER/USD"
    assert rule_for_ticker("KXGOLD15M-26DEC091200-15").key == "pyth_gold"


def test_the_close_guard_blocks_the_last_minutes():
    """Two minutes before the close an order can be rejected."""
    reason = close_guard_reason(1.5, 2.0)
    assert reason is not None
    assert "MARKET_INACTIVE" in reason
    # Exactly at the limit is still allowed.
    assert close_guard_reason(2.0, 2.0) is None
    assert close_guard_reason(7.0, 2.0) is None


def test_the_close_guard_is_off_without_a_number():
    assert close_guard_reason(0.5, 0) is None
    assert close_guard_reason(0.5, -1) is None
    # An unknown close time is not a reason to stay silent.
    assert close_guard_reason(None, 2.0) is None


def test_the_exit_warning_appears_close_to_the_expiry():
    warning = exit_rejection_warning(1.0, 2.0)
    assert warning is not None
    assert "MARKET_INACTIVE" in warning
    assert exit_rejection_warning(9.0, 2.0) is None
    assert exit_rejection_warning(1.0, 0) is None


def test_the_rule_of_an_unknown_series_is_not_guessed():
    """
    A series the bot does not know gets no benchmark name.

    SPX, WTI or copper are not the crypto RTI, so the rule stays unnamed
    instead of labelling them with the benchmark of another series.
    """
    assert rule_for_asset("spx").key == "unknown"
    assert rule_for_asset("btc").key == "cf_benchmarks"
    assert rule_for_ticker("KXSPX15M-26DEC170100-00").key == "unknown"
    market = {
        "ticker": "KXSPX15M-26DEC170100-00",
        "status": "finalized",
        "expiration_value": "6120.55",
    }
    note = reference_note(market)
    assert "official reference 6120.55" in note
    assert "Kalshi official settlement" in note
    assert "CF Benchmarks" not in note


def test_the_official_price_keeps_the_digits_kalshi_wrote():
    """The note carries the published value, not a re-formatted one."""
    market = {"ticker": "KXBTC15M-26DEC170030-30", "expiration_value": "45055.847"}
    note = reference_note(market)
    assert "official reference 45055.847" in note


def test_the_alert_window_has_to_match_the_contract_window():
    """The quota buckets are aligned to the epoch: only 900 s lines up."""
    assert CONTRACT_WINDOW_S == 900
    assert window_problem(900) is None
    assert window_problem(300) is not None
    assert window_problem(0) is not None


def test_the_alert_window_may_span_several_contracts():
    """
    A window of 1800 s still starts at the contract quarters.

    The buckets are aligned to the epoch, so a window that is a whole
    number of contract windows keeps them on :00/:15/:30/:45.
    """
    assert window_problem(1800) is None
    assert window_problem(2700) is None
    assert window_problem(450) is not None


def test_the_contract_carries_the_official_settlement():
    """The contract knows the price and the moment it was settled."""
    contract = parse_contract(FINALIZED_MARKET)
    assert contract.expiration_value == 45055.84
    assert contract.result == "yes"
    assert contract.settlement_ts > 0


def test_the_reference_note_names_the_official_source():
    note = reference_note(FINALIZED_MARKET, rule_for_ticker(FINALIZED_MARKET["ticker"]))
    assert "official reference 45055.84" in note
    assert "CF Benchmarks RTI" in note
    assert reference_note({"status": "active"}) == ""


# ------------------------------------------------------------- the engine
class FakeTelegram:
    def __init__(self) -> None:
        self.messages = []

    async def send(self, text: str, chat_id=None) -> bool:
        self.messages.append(text)
        return True


class FakeKalshi:
    """A Kalshi client that answers with one market payload (read only)."""

    def __init__(self, market=None) -> None:
        self.market = market if market is not None else {}
        self.calls = 0

    async def get_market(self, ticker: str) -> dict:
        self.calls += 1
        return dict(self.market)


def _contract(close_time: float, tag: str = "15") -> Contract:
    return Contract(
        ticker=f"KXGOLD15M-26DEC091200-{tag}",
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


def _series(now: float):
    return series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])


def _fake_evaluator(entry=10, direction="YES"):
    """A setup that always wants to fire - so the guard is what we test."""

    def evaluate(ctx):
        return Candidate(
            asset=ctx.asset,
            setup=ctx.setup,
            direction=direction,
            entry_ask=entry,
            max_entry=entry + 5,
            take_profit_cents=0,
            target_price=ctx.contract.target_price,
            price_at_alert=ctx.price,
            minutes_left=ctx.minutes_left,
            reasons=["fake"],
        )

    return evaluate


def _only(config, assets=("gold",), setups=("dip",)) -> None:
    for name in list(config.raw["assets"]):
        cfg = config.raw["assets"][name]
        for setup in ("dip", "momentum", "fade"):
            cfg["setups"].setdefault(setup, {})["enabled"] = setup in setups and name in assets
        cfg["enabled"] = name in assets


def _engine(config, tmp_path, now=1500.0, close_time=1900.0, market=None):
    _only(config)
    contracts = {"gold": _contract(close_time)}
    series = {"gold": _series(now)}
    config.raw["risk"]["max_alerts_per_window"] = 0     # isolate the guard
    client = FakeKalshi(market)
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=FakeTelegram(),
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts=contracts,
        series=series,
        kalshi_client=client,
        clock=lambda: now,
    )
    return engine, client


def _evaluators(monkeypatch):
    monkeypatch.setattr(
        "k15m.engine.EVALUATORS",
        {"dip": _fake_evaluator(10, "YES"), "momentum": _fake_evaluator(10, "NO")},
    )


def test_no_alert_is_advised_close_to_the_close(config, tmp_path, monkeypatch):
    """
    The contract closes in 4 minutes and the guard is 5 minutes.

    Kalshi rejects an order that is placed in the last minutes before the
    close (MARKET_INACTIVE), so the bot does not advise one.
    """
    _evaluators(monkeypatch)
    config.raw["settlement"]["min_minutes_left"] = 5
    engine, _client = _engine(config, tmp_path, now=1500.0, close_time=1740.0)
    asyncio.run(engine.tick(1500.0))
    assert engine.telegram.messages == []
    assert "MARKET_INACTIVE" in engine._watch_notes["gold"]


def test_the_guard_does_not_change_the_ordinary_alert(config, tmp_path, monkeypatch):
    """A contract with 6 minutes left still alerts."""
    _evaluators(monkeypatch)
    config.raw["settlement"]["min_minutes_left"] = 5
    engine, _client = _engine(config, tmp_path, now=1500.0, close_time=1900.0)
    asyncio.run(engine.tick(1500.0))
    assert len(engine.telegram.messages) == 1


def test_the_shipped_guard_cuts_nothing_today(config):
    """
    The guard is on, but the setups are stricter than it is.

    The dip setup needs 4 minutes left, so the 2-minute guard of
    config.yaml does not block a single alert today - it is the
    exchange-level guard for a setup that is loosened later.
    """
    assert int(config.get("settlement.min_minutes_left", 0)) == 2
    floors = [
        int(config.setup_cfg(asset, setup).get("min_minutes_left", 0))
        for asset in config.asset_names
        for setup in ("dip", "momentum", "fade")
        if config.setup_cfg(asset, setup).get("enabled")
    ]
    assert floors, "at least one setup is enabled"
    assert min(floors) >= 2


def test_the_exit_advisory_warns_about_a_rejected_order(config, tmp_path):
    """Close to the expiry an exit order may not fill."""
    config.raw["settlement"]["min_minutes_left"] = 2
    engine, _client = _engine(config, tmp_path)
    alert = ActiveAlert(
        key="gold|dip|KXGOLD15M-26DEC091200-15",
        asset="gold",
        setup="dip",
        ticker="KXGOLD15M-26DEC091200-15",
        direction="YES",
        entry_ask=10,
        max_entry=15,
        tp_cents=0,
        tp_target=None,
        target_price=2651.0,
        close_time=1900.0,
        alerted_ts=1500.0,
    )
    text = engine.format_stop_advisory(alert, 5, 5, now=1890.0)
    assert "MARKET_INACTIVE" in text
    # With plenty of time left there is no such warning.
    early = engine.format_stop_advisory(alert, 5, 5, now=1500.0)
    assert "MARKET_INACTIVE" not in early


# ------------------------------------------- the official settlement
def test_the_live_alert_waits_for_the_official_result(config, tmp_path, monkeypatch):
    """
    Kalshi finalizes a contract seconds after the close.

    Until it does, the alert stays open: the row is written when the
    answer arrives, not before.
    """
    _evaluators(monkeypatch)
    config.raw["settlement"]["use_official_result"] = True
    engine, _client = _engine(config, tmp_path, now=1500.0, close_time=1900.0)
    asyncio.run(engine.tick(1500.0))
    assert len(engine.telegram.messages) == 1
    asyncio.run(engine.check_open_alerts(1901.0))
    rows = read_rows(engine.logbook.path)
    assert rows[0]["outcome"] == ""      # still open
    assert engine._active                # the alert is still watched


def test_the_live_alert_books_the_official_result(config, tmp_path, monkeypatch):
    """
    The official verdict wins over the bot's own reading.

    The bot read 2650.0 (below the 2651.0 strike - a loss), Kalshi
    settled the contract at 2651.50 (a win).  The journal books Kalshi's
    verdict and keeps the price the bot read in its own column.
    """
    _evaluators(monkeypatch)
    config.raw["settlement"]["use_official_result"] = True
    market = {
        "ticker": "KXGOLD15M-26DEC091200-15",
        "status": "finalized",
        "result": "yes",
        "expiration_value": "2651.50",
        "close_time": "2026-12-09T12:00:00Z",
        "settlement_ts": "2026-12-09T12:00:07Z",
    }
    engine, _client = _engine(config, tmp_path, now=1500.0, close_time=1900.0, market=market)
    asyncio.run(engine.tick(1500.0))
    asyncio.run(engine.check_open_alerts(1901.0))
    rows = read_rows(engine.logbook.path)
    assert rows[0]["outcome"] == "win"
    assert rows[0]["pnl_cents"] == "90.0"
    assert "settled with the official Kalshi result" in rows[0]["notes"]
    assert "official reference 2651.5" in rows[0]["notes"]
    # The price the bot read itself stays in its own column.
    assert rows[0]["settlement_price"] == "2650.0"


def test_the_live_alert_falls_back_to_its_own_price(config, tmp_path, monkeypatch):
    """When Kalshi does not finalize in time, the bot says so."""
    _evaluators(monkeypatch)
    config.raw["settlement"]["use_official_result"] = True
    config.raw["settlement"]["official_grace_s"] = 120
    engine, _client = _engine(config, tmp_path, now=1500.0, close_time=1900.0)
    asyncio.run(engine.tick(1500.0))
    asyncio.run(engine.check_open_alerts(2100.0))
    rows = read_rows(engine.logbook.path)
    assert rows[0]["outcome"] == "loss"     # the bot read 2650 < 2651
    assert rows[0]["pnl_cents"] == "-10.0"
    assert rows[0]["settlement_price"] == "2650.0"
    assert "Kalshi had not finalized the market in time" in rows[0]["notes"]


def test_a_grace_of_zero_does_not_wait(config, tmp_path):
    """0 is a real value: the alert is settled from the bot's own price."""
    config.raw["settlement"]["official_grace_s"] = 0
    engine, _client = _engine(config, tmp_path)
    assert engine._official_grace_s() == 0.0


def test_without_the_switch_the_alert_is_booked_from_the_bots_price(config, tmp_path, monkeypatch):
    """The default is unchanged: the bot books its own reading."""
    _evaluators(monkeypatch)
    # The switch is on in the shipped config since 2026-12-19 (P2-1); this
    # test is about the branch without it.
    config.raw["settlement"]["use_official_result"] = False
    engine, client = _engine(config, tmp_path, now=1500.0, close_time=1900.0)
    asyncio.run(engine.tick(1500.0))
    asyncio.run(engine.check_open_alerts(1901.0))
    rows = read_rows(engine.logbook.path)
    assert rows[0]["outcome"] == "loss"
    assert rows[0]["settlement_price"] == "2650.0"
    assert "official Kalshi result" not in rows[0]["notes"]
    assert client.calls == 0     # no market was read at all


def test_the_shipped_config_books_the_official_result(config):
    """P2-1: the shipped config settles on the result of the exchange."""
    assert config.get("settlement.use_official_result", False) is True


def test_the_shipped_config_keeps_the_dedup_off(config):
    """P1-6: the de-duplication of the two boxes is off until it is asked for."""
    assert config.get("dedup.enabled", False) is False
