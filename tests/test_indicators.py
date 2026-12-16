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


# ------------------------------------------------- the pinned (live) prices
def test_the_pinned_window_inputs_decide_the_pct_change():
    """The live run measured this pair - the replay has to use it as well."""
    series = series_from([(100, 100.0), (160, 101.0)])
    series.set_window_inputs(60, 110.0, 100.0)
    assert abs(series.pct_change(60, 160) - 10.0) < 1e-9


def test_a_pinned_window_without_a_start_price_has_no_move():
    series = series_from([(100, 100.0), (160, 101.0)])
    series.set_window_inputs(60, 110.0, None)
    assert series.pct_change(60, 160) is None


def test_the_pinned_tick_wins_over_a_newer_recorded_tick():
    """A tick recorded after the decision must not change it."""
    series = series_from([(100, 100.0), (200, 200.0)])
    series.set_override(190.0, 190.0)
    assert series.last_price() == 190.0
    assert series.last_ts() == 190.0


# ---------------------------------------------- the memory bound of the series
def test_the_out_of_order_tick_keeps_the_memory_bound():
    """A tick that arrives late must not throw the bound away.

    The out-of-order path rebuilds the deque.  If the rebuilt deque has no
    maxlen, the series grows without limit for the rest of the process'
    life - the bound is the only thing between a long run and an
    out-of-memory kill.
    """
    series = PriceSeries(maxlen=10)
    for i in range(10):
        series.add(100.0 + i, 1.0 + i)
    series.add(100.5, 2.5)  # arrives out of order

    assert series._ticks.maxlen == 10

    for i in range(50):
        series.add(200.0 + i, 3.0 + i)

    assert series._ticks.maxlen == 10
    assert len(series._ticks) == 10
    assert list(series._ticks) == sorted(series._ticks, key=lambda t: t.ts)
    # the newest ticks are the ones that are kept
    assert series._ticks[-1].ts == 249.0
    assert series._ticks[0].ts == 240.0


def test_the_out_of_order_tick_evicts_the_oldest_tick():
    """The tick that falls out is the oldest one, not a random one."""
    series = PriceSeries(maxlen=3)
    series.add(10.0, 100.0)
    series.add(20.0, 101.0)
    series.add(30.0, 102.0)
    series.add(5.0, 99.0)  # late arrival, older than everything we have

    assert [tick.ts for tick in series.ticks] == [10.0, 20.0, 30.0]
    assert len(series) == 3


def test_repeated_out_of_order_ticks_keep_the_memory_bound():
    """A feed that keeps delivering late ticks still stays bounded."""
    series = PriceSeries(maxlen=10)
    for i in range(10):
        series.add(100.0 + i, 1.0 + i)
    for i in range(50):
        series.add(100.0 - i * 0.5, 1.0)  # every one of them arrives late
        for j in range(20):
            series.add(300.0 + i * 20 + j, 2.0)

    assert series._ticks.maxlen == 10
    assert len(series._ticks) == 10
    assert list(series._ticks) == sorted(series._ticks, key=lambda t: t.ts)


def test_the_pinned_tick_keeps_the_feed_age():
    series = series_from([(100, 100.0), (150, 200.0)])
    series.set_override(150.0, 200.0)
    assert series.stale_seconds(160.0) == 10.0


def test_the_pinned_tick_does_not_move_the_settlement_price():
    """An alert is settled with the price at its close time."""
    series = series_from([(100, 100.0), (200, 200.0)])
    series.set_override(190.0, 190.0)
    # The tick at 200 is newer than the close time, the one at 100 is the
    # newest that is old enough - and the pinned tick must not change that.
    assert series.price_at_or_before(190.0) == 100.0


def test_the_pinned_window_low_counts_for_the_bounce():
    series = series_from([(100, 100.0), (130, 90.0), (160, 95.0)])
    assert series.min_since(100.0, 160.0) == 90.0
    # The sampled ticks never saw 80 - the live run did.
    series.set_window_low(60.0, 80.0, 120.0)
    assert series.min_since(100.0, 160.0) == 80.0


def test_the_pinned_window_low_survives_the_float_arithmetic():
    """The window length is a difference of two timestamps - it is never exact."""
    now = 1797302400.081
    series = series_from([(now - 60, 90.0), (now, 95.0)])
    series.set_window_low(60.0, 80.0, now - 30)
    assert series.min_since(now - 60.0, now) == 80.0


def test_clearing_the_pins_gives_the_series_back():
    series = series_from([(100, 100.0), (200, 200.0)])
    series.set_override(190.0, 190.0)
    series.set_window_inputs(60, 190.0, 100.0)
    series.set_window_low(60.0, 80.0, 120.0)
    series.clear_pins()
    assert series.last_price() == 200.0
    assert series.pct_change(60, 200) == 100.0
    assert series.min_since(100.0, 200.0) == 100.0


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
