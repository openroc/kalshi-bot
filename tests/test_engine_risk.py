"""The engine asks the risk layer before it advises (P0-4).

The limits are read from the ``risk`` section of the configuration.  While
every limit is off the engine behaves exactly as it did before the risk
layer existed; with a number in the configuration an alert that the limit
refuses is neither sent nor written to the journal.
"""

from __future__ import annotations

import asyncio

from conftest import series_from

from k15m.engine import Engine
from k15m.kalshi import Contract
from k15m.logbook import Logbook
from k15m.settings_store import SettingsStore
from k15m.setups import Candidate


class FakeTelegram:
    def __init__(self) -> None:
        self.messages = []

    async def send(self, text: str, chat_id=None) -> bool:
        self.messages.append(text)
        return True


def _contract(asset: str, close_time: float, tag: str = "15") -> Contract:
    return Contract(
        ticker=f"KX{asset.upper()}15M-26DEC091200-{tag}",
        event_ticker=f"KX{asset.upper()}15M-26DEC091200",
        series_ticker=f"KX{asset.upper()}15M",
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


def _engine(config, tmp_path, now=1500.0, assets=("gold",)):
    contracts = {name: _contract(name, 1900.0) for name in assets}
    series = {name: _series(now) for name in assets}
    config.raw["risk"]["max_alerts_per_window"] = 0
    return Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=FakeTelegram(),
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts=contracts,
        series=series,
        clock=lambda: now,
    )


def _evaluators(monkeypatch, entry=10):
    monkeypatch.setattr(
        "k15m.engine.EVALUATORS",
        {"dip": _fake_evaluator(entry, "YES")},
    )


def _journal_rows(tmp_path):
    from k15m.report import read_rows

    return read_rows(tmp_path / "alerts.csv")


# ------------------------------------------------------------- the defaults
def test_without_a_limit_the_alert_goes_out(config, tmp_path, monkeypatch):
    _only(config)
    _evaluators(monkeypatch)
    engine = _engine(config, tmp_path)
    asyncio.run(engine.tick(1500.0))
    assert len(engine.telegram.messages) == 1
    assert len(_journal_rows(tmp_path)) == 1


def test_the_engine_reads_the_limits_of_the_configuration(config, tmp_path, monkeypatch):
    config.raw["risk"]["max_trade_cents"] = 15
    _only(config)
    _evaluators(monkeypatch)
    engine = _engine(config, tmp_path)
    assert engine._risk.limits.max_trade_cents == 15


# ------------------------------------------------------------ the trade size
def test_a_trade_that_is_too_big_is_neither_sent_nor_journalled(
    config, tmp_path, monkeypatch
):
    config.raw["risk"]["max_trade_cents"] = 5
    _only(config)
    _evaluators(monkeypatch, entry=20)
    engine = _engine(config, tmp_path)
    asyncio.run(engine.tick(1500.0))
    assert engine.telegram.messages == []
    assert _journal_rows(tmp_path) == []
    assert engine._watch_reasons["gold"]["dip"].startswith("blocked by risk limit")
    assert "max_trade_cents" not in engine._watch_reasons["gold"]["dip"]
    assert "trade size 20c" in engine._watch_reasons["gold"]["dip"]


def test_a_trade_within_the_limit_goes_out(config, tmp_path, monkeypatch):
    config.raw["risk"]["max_trade_cents"] = 25
    _only(config)
    _evaluators(monkeypatch, entry=20)
    engine = _engine(config, tmp_path)
    asyncio.run(engine.tick(1500.0))
    assert len(engine.telegram.messages) == 1


# -------------------------------------------------------- the daily circuit breaker
def test_the_daily_loss_limit_stops_the_advice(config, tmp_path, monkeypatch):
    config.raw["risk"]["max_daily_loss_cents"] = 50
    _only(config)
    _evaluators(monkeypatch)
    engine = _engine(config, tmp_path)
    engine._risk.note_pnl(-50, 1500.0)
    asyncio.run(engine.tick(1500.0))
    assert engine.telegram.messages == []
    assert _journal_rows(tmp_path) == []
    assert "daily loss limit" in engine._watch_reasons["gold"]["dip"]


def test_the_daily_alert_limit_stops_the_advice(config, tmp_path, monkeypatch):
    config.raw["risk"]["max_daily_alerts"] = 1
    _only(config)
    _evaluators(monkeypatch)
    engine = _engine(config, tmp_path)
    # One alert already went out today.
    engine._risk.note_alert(1500.0)
    asyncio.run(engine.tick(1500.0))
    assert engine.telegram.messages == []
    assert _journal_rows(tmp_path) == []
    assert "daily alert limit" in engine._watch_reasons["gold"]["dip"]


# ------------------------------------------------------------------ a restart
def test_a_restart_does_not_reset_the_daily_loss_limit(config, tmp_path, monkeypatch):
    """
    The journal holds the P/L of the day, so the limit survives a restart.
    """
    config.raw["risk"]["max_daily_loss_cents"] = 50
    _only(config)
    _evaluators(monkeypatch)
    engine = _engine(config, tmp_path)
    asyncio.run(engine.tick(1500.0))
    assert len(engine.telegram.messages) == 1
    # The alert was booked as a loss of 10c.
    from k15m.logbook import Logbook

    engine.logbook.update_alert(
        {"ticker": "KXGOLD15M-26DEC091200-15", "alert_ts": 1500.0, "setup": "dip"},
        {"outcome": "loss", "pnl_cents": -10},
    )

    # A new process reads the journal back.
    config.raw["risk"]["max_daily_loss_cents"] = 5
    restarted = _engine(config, tmp_path)
    assert restarted._risk.daily_pnl(1621.0) == -10
    asyncio.run(restarted.tick(1621.0))
    assert len(restarted.telegram.messages) == 0


# --------------------------------------------------------- the day of a P/L
def test_the_pnl_of_an_alert_that_crosses_midnight_stays_on_its_alert_day(
    config, tmp_path, monkeypatch
):
    """
    The journal does not record when a position was closed, so the realized
    P/L is booked on the day the *alert* fired.  Otherwise the live path and
    the seeded path would disagree at midnight, and a limit that depends on
    whether the bot restarted would not be a limit.
    """
    import time as _time

    # 23:59:50 local time, ten minutes before the close of the contract.
    alert_ts = _time.mktime(_time.localtime()[:3] + (23, 59, 50, 0, 0, -1))
    close_ts = alert_ts + 600.0
    assert _time.strftime("%Y-%m-%d", _time.localtime(alert_ts)) != _time.strftime(
        "%Y-%m-%d", _time.localtime(close_ts)
    )

    contract = Contract(
        ticker="KXGOLD15M-26DEC091200-15",
        event_ticker="KXGOLD15M-26DEC091200",
        series_ticker="KXGOLD15M",
        target_price=2651.0,
        open_time=alert_ts - 300.0,
        close_time=close_ts,
        yes_bid=8,
        yes_ask=10,
        no_bid=90,
        no_ask=92,
        volume=500,
    )
    # The price at the close is below the target: the YES position loses.
    series = {"gold": series_from([(alert_ts, 2645.0), (close_ts, 2640.0)])}

    _only(config)
    _evaluators(monkeypatch)
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=FakeTelegram(),
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": contract},
        series=series,
        clock=lambda: alert_ts,
    )
    asyncio.run(engine.tick(alert_ts))
    assert len(engine.telegram.messages) == 1

    # The contract closes after midnight.
    asyncio.run(engine.check_open_alerts(close_ts))

    # The loss is booked on the day of the alert ...
    assert engine._risk.daily_pnl(alert_ts) == -10
    # ... and not on the day it was realized.
    assert engine._risk.daily_pnl(close_ts) == 0

    # A restart reads the same day out of the journal.
    from k15m.risk import RiskBook, RiskLimits

    book = RiskBook(RiskLimits())
    book.seed_from_rows(_journal_rows(tmp_path))
    assert book.daily_pnl(alert_ts) == -10
    assert book.daily_pnl(close_ts) == 0
