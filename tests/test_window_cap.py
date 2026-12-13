"""
The per-window alert cap.

The journal showed that the noisy windows were the busy ones: 21 of 39
windows held two or more alerts and carried 77% of the P/L, and the worst
window held nine alerts that all lost.  The bot now refuses to fire more
than ``risk.max_alerts_per_window`` alerts inside one 15-minute window.

These tests pin down the behaviour:

  * the cap is enforced across all assets (it is a window cap, not an
    asset cap),
  * the window is aligned to the Kalshi contract quarters,
  * a new window starts with a fresh allowance,
  * ``0`` switches the cap off,
  * a restart in the middle of a window does not hand out a fresh
    allowance (the counter is seeded from the journal).
"""

from __future__ import annotations

import asyncio

from conftest import series_from

from k15m.engine import Engine
from k15m.kalshi import Contract
from k15m.logbook import Logbook
from k15m.settings_store import SettingsStore


class FakeTelegram:
    def __init__(self) -> None:
        self.messages = []

    async def send(self, text: str, chat_id=None) -> bool:
        self.messages.append(text)
        return True


def _only_dip(config, assets=("gold", "silver", "btc")) -> None:
    """Switch every setup off except the dip on the listed assets."""
    for name in list(config.raw["assets"]):
        for setup in ("dip", "momentum", "fade"):
            config.raw["assets"][name]["setups"].setdefault(setup, {})["enabled"] = False
        config.raw["assets"][name]["enabled"] = name in assets
    for name in assets:
        config.raw["assets"][name]["setups"]["dip"]["enabled"] = True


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


def _engine(config, tmp_path, now, cap=2, assets=("gold", "silver", "btc")):
    contracts = {name: _contract(name, now + 400.0) for name in assets}
    series = {name: _series(now) for name in assets}
    config.raw["risk"]["max_alerts_per_window"] = cap
    return Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=FakeTelegram(),
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts=contracts,
        series=series,
        clock=lambda: now,
    )


# ------------------------------------------------------------- the basics
def test_the_shipped_config_has_a_cap(config):
    """config.yaml caps the alerts per window."""
    risk = config.get("risk", {}) or {}
    assert int(risk.get("max_alerts_per_window", 0)) >= 1
    assert float(risk.get("alert_window_s", 0)) == 900


def test_the_window_is_aligned_to_the_contract_quarters(config, tmp_path):
    """The buckets start at :00, :15, :30 and :45 (UTC)."""
    from datetime import datetime, timezone

    engine = _engine(config, tmp_path, now=1797000000.0, cap=2)
    for ts in (1797000000.0, 1797000123.0, 1797000899.9, 1797000900.0):
        start = engine._window_bucket(ts) * 900
        minute = datetime.fromtimestamp(start, timezone.utc).minute
        assert minute % 15 == 0, f"{start} is not on a quarter hour"
    # Two timestamps 899 seconds apart can still share a bucket, 901 never do.
    start = engine._window_bucket(1797000000.0) * 900
    assert engine._window_bucket(start) == engine._window_bucket(start + 899.0)
    assert engine._window_bucket(start) != engine._window_bucket(start + 901.0)


def test_the_cap_stops_the_third_alert_of_the_window(config, tmp_path):
    """Three assets want to alert, the cap lets two of them through."""
    _only_dip(config)
    now = 1500.0
    engine = _engine(config, tmp_path, now=now, cap=2, assets=("gold", "silver", "btc"))
    asyncio.run(engine.tick(now))
    assert len(engine.telegram.messages) == 2
    assert engine._window_count(now) == 2


def test_the_cap_counts_across_assets(config, tmp_path):
    """The cap is per window, not per asset."""
    _only_dip(config)
    now = 1500.0
    engine = _engine(config, tmp_path, now=now, cap=1, assets=("gold", "silver", "btc"))
    asyncio.run(engine.tick(now))
    assert len(engine.telegram.messages) == 1
    # The two blocked setups say why they did not fire.
    reasons = [
        reason
        for asset_reasons in engine._watch_reasons.values()
        for reason in asset_reasons.values()
    ]
    assert any("window cap reached" in reason for reason in reasons)


def test_a_new_window_starts_with_a_fresh_allowance(config, tmp_path):
    """The counter is per window, not per day."""
    _only_dip(config)
    now = 1500.0
    engine = _engine(config, tmp_path, now=now, cap=2, assets=("gold", "silver", "btc"))
    asyncio.run(engine.tick(now))
    assert len(engine.telegram.messages) == 2

    later = now + 900.0
    for name in ("gold", "silver", "btc"):
        engine.contracts[name] = _contract(name, later + 400.0, tag="30")
        engine.series[name] = _series(later)
    asyncio.run(engine.tick(later))
    assert len(engine.telegram.messages) == 4


def test_a_cap_of_zero_switches_the_guard_off(config, tmp_path):
    """0 means "no limit"."""
    _only_dip(config)
    now = 1500.0
    engine = _engine(config, tmp_path, now=now, cap=0, assets=("gold", "silver", "btc"))
    asyncio.run(engine.tick(now))
    assert len(engine.telegram.messages) == 3


# ------------------------------------------------------------- the restart
def test_a_restart_does_not_hand_out_a_fresh_allowance(config, tmp_path):
    """
    The counter lives in memory.

    Without seeding it from the journal, a restart in the middle of a
    busy window would allow another full set of alerts.
    """
    _only_dip(config)
    now = 1500.0
    logbook = Logbook(tmp_path / "alerts.csv")
    logbook.add_alert({"alert_ts": now - 10.0, "asset": "gold", "setup": "dip",
                       "ticker": "KXGOLD15M-26DEC091200-15"})
    config.raw["risk"]["max_alerts_per_window"] = 2
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=FakeTelegram(),
        logbook=logbook,
        contracts={name: _contract(name, now + 400.0) for name in ("gold", "silver", "btc")},
        series={name: _series(now) for name in ("gold", "silver", "btc")},
        clock=lambda: now,
    )
    assert engine._window_count(now) == 1
    asyncio.run(engine.tick(now))
    # The journal already holds one alert of this window, so only one more fits.
    assert len(engine.telegram.messages) == 1


def test_the_journal_counts_only_the_current_window(config, tmp_path):
    """An alert of an earlier window does not eat the allowance."""
    logbook = Logbook(tmp_path / "alerts.csv")
    now = 1500.0
    logbook.add_alert({"alert_ts": now - 900.0, "asset": "gold", "setup": "dip",
                       "ticker": "KXGOLD15M-26DEC091200-15"})
    assert logbook.count_since(now - 900.0) == 1
    assert logbook.count_since(now) == 0
