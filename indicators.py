"""Pure-python technical indicators (no numpy needed)."""

from __future__ import annotations
from typing import List, Tuple, Optional


def sma(values: List[float], period: int) -> Optional[float]:
    if len(values) < period or period <= 0:
        return None
    return sum(values[-period:]) / period


def ema(values: List[float], period: int) -> Optional[float]:
    if len(values) < period or period <= 0:
        return None
    k = 2 / (period + 1)
    e = values[-period]
    for v in values[-period + 1:]:
        e = v * k + e * (1 - k)
    return e


def ema_series(values: List[float], period: int) -> List[float]:
    """Full EMA series (seeded with SMA)."""
    if len(values) < period or period <= 0:
        return []
    k = 2 / (period + 1)
    out = []
    e = sum(values[:period]) / period
    out.append(e)
    for v in values[period:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def rsi(closes: List[float], period: int = 14) -> Optional[float]:
    if len(closes) < period + 1:
        return None
    gains, losses = [], []
    for i in range(-period, 0):
        ch = closes[i] - closes[i - 1]
        gains.append(max(ch, 0))
        losses.append(max(-ch, 0))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def bollinger(closes: List[float], period: int = 20, std_mult: float = 2.0):
    """Returns dict with mid/upper/lower/percent_b/bandwidth or None."""
    if len(closes) < period:
        return None
    window = closes[-period:]
    mid = sum(window) / period
    var = sum((x - mid) ** 2 for x in window) / period
    sd = var ** 0.5
    upper = mid + std_mult * sd
    lower = mid - std_mult * sd
    price = closes[-1]
    pct_b = (price - lower) / (upper - lower) if upper != lower else 0.5
    bandwidth = (upper - lower) / mid if mid else 0
    return {"mid": mid, "upper": upper, "lower": lower,
            "percent_b": pct_b, "bandwidth": bandwidth, "std": sd}


def rolling_high(values: List[float], lookback: int) -> Optional[float]:
    if not values:
        return None
    return max(values[-lookback:])


def rolling_low(values: List[float], lookback: int) -> Optional[float]:
    if not values:
        return None
    return min(values[-lookback:])


def pct_change(new: float, old: float) -> float:
    if old == 0:
        return 0.0
    return (new - old) / old * 100.0


def momentum_pct(closes: List[float], lookback: int) -> Optional[float]:
    if len(closes) <= lookback:
        return None
    return pct_change(closes[-1], closes[-lookback - 1])


def short_volatility(closes: List[float], lookback: int = 10) -> float:
    """Mean absolute % move per tick over lookback (proxy for volatility)."""
    if len(closes) < lookback + 1:
        return 0.0
    moves = []
    for i in range(-lookback, 0):
        if closes[i - 1]:
            moves.append(abs(closes[i] / closes[i - 1] - 1) * 100)
    return sum(moves) / len(moves) if moves else 0.0


def consecutive_direction(closes: List[float], n: int = 3) -> Tuple[int, int]:
    """Count consecutive up / down closes at the tail."""
    ups = downs = 0
    for i in range(len(closes) - 1, max(len(closes) - 1 - n, 0), -1):
        if closes[i] > closes[i - 1]:
            if downs == 0:
                ups += 1
            else:
                break
        elif closes[i] < closes[i - 1]:
            if ups == 0:
                downs += 1
            else:
                break
        else:
            break
    return ups, downs


def macd(closes: List[float], fast: int = 12, slow: int = 26, signal: int = 9):
    """Returns (macd_line, signal_line, histogram) or None if not enough data."""
    if len(closes) < slow + signal:
        return None
    fast_e = ema_series(closes, fast)
    slow_e = ema_series(closes, slow)
    # align: slow series is shorter; trim fast series tail to match
    macd_line_series = [f - s for f, s in zip(fast_e[-len(slow_e):], slow_e)]
    if len(macd_line_series) < signal:
        return None
    k = 2 / (signal + 1)
    sig = macd_line_series[-signal]
    for v in macd_line_series[-signal + 1:]:
        sig = v * k + sig * (1 - k)
    macd_now = macd_line_series[-1]
    return {"macd": macd_now, "signal": sig, "hist": macd_now - sig}
