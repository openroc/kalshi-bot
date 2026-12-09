"""Tests for the pure math helpers."""

from __future__ import annotations

from conftest import series_from

from k15m.indicators import (
    PriceSeries,
    correlation,
    ema,
    minute_returns,
    pearson,
    trend_from_bars,
)


def test_pct_change_uses_window():
    series = series_from([(100, 100.0), (160, 101.0)])
    assert abs(series.pct_change(60, 160) - 1.0) < 1e-9


def test_pct_change_none_without_history():
    series = PriceSeries()
    assert series.pct_change(60, 100) is None


def test_min_since():
    series = series_from([(0, 10.0), (10, 8.0), (20, 9.0)])
    assert series.min_since(0) == 8.0
    assert series.min_since(15) == 9.0


def test_ema_needs_enough_data():
    assert ema([1, 2, 3], 5) is None
    value = ema([1.0] * 10, 5)
    assert value == 1.0


def test_trend_up_down_flat():
    up = trend_from_bars([(i, 100 + i) for i in range(60)], 12, 26, 0.02)
    down = trend_from_bars([(i, 200 - i) for i in range(60)], 12, 26, 0.02)
    flat = trend_from_bars([(i, 100) for i in range(60)], 12, 26, 0.02)
    assert up == "up"
    assert down == "down"
    assert flat == "flat"


def test_trend_unknown_without_bars():
    assert trend_from_bars([], 12, 26) == "unknown"


def test_pearson_perfect_correlation():
    assert abs(pearson([1, 2, 3], [2, 4, 6]) - 1.0) < 1e-9


def test_pearson_needs_samples():
    assert pearson([1], [1]) is None


def test_minute_returns_and_correlation():
    a = series_from([(i * 10, 100 + i) for i in range(200)])
    b = series_from([(i * 10, 50 + 2 * i) for i in range(200)])
    returns = minute_returns(a, 5, 2000)
    assert len(returns) >= 3
    assert correlation(a, b, 5, 2000) is not None
