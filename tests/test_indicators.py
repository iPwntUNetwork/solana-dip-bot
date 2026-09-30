"""Unit tests for the pure-python technical indicators."""

from __future__ import annotations

import math

import indicators as I


def test_sma_basic_and_insufficient():
    assert I.sma([1.0, 2.0, 3.0, 4.0, 5.0], 5) == 3.0
    assert I.sma([1.0, 2.0, 3.0], 5) is None
    assert I.sma([1.0, 2.0, 3.0], 0) is None


def test_ema_matches_manual_recursion():
    vals = [1.0, 2.0, 3.0, 4.0, 5.0]
    period = 3
    k = 2 / (period + 1)
    e = vals[-period]
    for v in vals[-period + 1:]:
        e = v * k + e * (1 - k)
    got = I.ema(vals, period)
    assert got is not None and math.isclose(got, e, rel_tol=1e-12)
    assert I.ema([1.0, 2.0], 5) is None


def test_ema_series_seeded_with_sma():
    vals = [1.0, 2.0, 3.0, 4.0, 5.0]
    series = I.ema_series(vals, 3)
    assert series[0] == 2.0  # SMA of first 3
    assert len(series) == len(vals) - 3 + 1
    assert I.ema_series([1.0, 2.0], 5) == []


def test_rsi_all_gains_is_100():
    closes = [float(i) for i in range(1, 20)]
    assert I.rsi(closes, 14) == 100.0


def test_rsi_all_losses_is_zero():
    closes = [float(i) for i in range(20, 1, -1)]
    assert I.rsi(closes, 14) == 0.0


def test_rsi_flat_is_50():
    closes = [5.0] * 20
    assert I.rsi(closes, 14) == 50.0


def test_rsi_insufficient_data():
    assert I.rsi([1.0, 2.0], 14) is None


def test_bollinger_bands_and_percent_b():
    closes = [10.0] * 20
    bb = I.bollinger(closes, 20, 2.0)
    assert bb is not None
    assert bb["mid"] == 10.0
    assert bb["upper"] == 10.0 and bb["lower"] == 10.0
    assert bb["percent_b"] == 0.5  # degenerate band -> neutral
    assert bb["bandwidth"] == 0.0


def test_bollinger_insufficient():
    assert I.bollinger([1.0, 2.0], 20) is None


def test_rolling_high_low():
    vals = [1.0, 5.0, 3.0, 9.0, 2.0]
    assert I.rolling_high(vals, 3) == 9
    assert I.rolling_low(vals, 3) == 2
    assert I.rolling_high([], 3) is None
    assert I.rolling_low([], 3) is None


def test_pct_change_zero_guard():
    assert I.pct_change(110, 100) == 10.0
    assert I.pct_change(5, 0) == 0.0


def test_momentum_pct():
    closes = [100.0, 101.0, 102.0, 110.0]
    assert I.momentum_pct(closes, 3) == 10.0
    assert I.momentum_pct([1.0, 2.0], 5) is None


def test_short_volatility_flat_is_zero():
    assert I.short_volatility([5.0] * 20, 10) == 0.0
    assert I.short_volatility([1.0, 2.0], 10) == 0.0


def test_consecutive_direction():
    ups, downs = I.consecutive_direction([1.0, 2.0, 3.0, 4.0], 3)
    assert ups == 3 and downs == 0
    ups, downs = I.consecutive_direction([4.0, 3.0, 2.0, 1.0], 3)
    assert downs == 3 and ups == 0


def test_macd_shape_and_insufficient():
    closes = [float(100 + i) for i in range(60)]
    m = I.macd(closes)
    assert m is not None
    assert set(m) == {"macd", "signal", "hist"}
    assert math.isclose(m["hist"], m["macd"] - m["signal"], rel_tol=1e-9)
    assert I.macd([1.0] * 10) is None
