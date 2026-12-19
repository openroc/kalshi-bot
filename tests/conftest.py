"""Shared helpers for the test suite."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Make the project importable when pytest is started from the project folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from k15m.config import Config  # noqa: E402
from k15m.indicators import PriceSeries  # noqa: E402
from k15m.kalshi import Contract  # noqa: E402
from k15m.settings_store import SettingsStore  # noqa: E402
from k15m.setups import OddsHistory  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def config(tmp_path) -> Config:
    """
    The real config.yaml with an isolated (empty) runtime store.

    The machine-local overlay is **not** merged in: the tests have to
    describe the shipped configuration, and a box that wrote a
    ``config.local.yaml`` next to it must not change that.
    """
    store = SettingsStore(tmp_path / "settings.json")
    return Config.load(
        PROJECT_ROOT / "config.yaml", settings=store, use_local_overlay=False
    )


@pytest.fixture()
def contract() -> Contract:
    return Contract(
        ticker="KXGOLD15M-26DEC091200-15",
        event_ticker="KXGOLD15M-26DEC091200",
        series_ticker="KXGOLD15M",
        target_price=2651.0,
        open_time=1_000.0,
        close_time=1_900.0,
        yes_bid=8,
        yes_ask=10,
        no_bid=90,
        no_ask=92,
        volume=500,
    )


def series_from(points) -> PriceSeries:
    """Build a PriceSeries from [(ts, price), ...]."""
    series = PriceSeries()
    for ts, price in points:
        series.add(ts, price)
    return series


def make_context(contract, series, now, ask_yes=10, ask_no=90, settings=None, setup="dip"):
    from k15m.setups import SetupContext

    return SetupContext(
        asset="gold",
        now=now,
        contract=contract,
        price=series.last_price(),
        series=series,
        ask_yes=ask_yes,
        ask_no=ask_no,
        minutes_left=contract.minutes_left(now),
        odds=OddsHistory(window_s=600.0),
        settings=settings or {},
        setup=setup,
    )
