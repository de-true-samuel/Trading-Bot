"""Deterministic, non-repainting technical indicators for strategy evaluation."""

from __future__ import annotations

import math

import pandas as pd

from bot.domain import InvalidDomainValueError


def ema(close: pd.Series[float], period: int) -> pd.Series[float]:
    """Compute standard recursive Exponential Moving Average (adjust=False)."""
    if period < 1:
        raise InvalidDomainValueError(f"ema period must be >= 1; got {period}")
    return close.astype("float64").ewm(span=period, adjust=False, min_periods=period).mean()


def atr(
    high: pd.Series[float],
    low: pd.Series[float],
    close: pd.Series[float],
    period: int = 14,
) -> pd.Series[float]:
    """Compute Wilder's Average True Range (SMA-seeded RMA with alpha = 1 / period)."""
    if period < 1:
        raise InvalidDomainValueError(f"atr period must be >= 1; got {period}")
    if not (len(high) == len(low) == len(close)):
        raise InvalidDomainValueError("high, low, and close series must have equal length")

    n = len(close)
    if n == 0:
        return pd.Series(dtype="float64", index=close.index)

    h_vals = high.astype("float64").to_list()
    l_vals = low.astype("float64").to_list()
    c_vals = close.astype("float64").to_list()

    tr_vals: list[float] = []
    for i in range(n):
        hl = h_vals[i] - l_vals[i]
        if i == 0:
            tr_vals.append(hl)
        else:
            prev_c = c_vals[i - 1]
            tr_vals.append(max(hl, abs(h_vals[i] - prev_c), abs(l_vals[i] - prev_c)))

    atr_vals: list[float] = [math.nan] * n
    if n >= period:
        seed = sum(tr_vals[:period]) / period
        atr_vals[period - 1] = seed
        prev_atr = seed
        for i in range(period, n):
            prev_atr = ((prev_atr * (period - 1)) + tr_vals[i]) / period
            atr_vals[i] = prev_atr

    return pd.Series(atr_vals, index=close.index, dtype="float64")


def donchian_upper(high: pd.Series[float], period: int = 20) -> pd.Series[float]:
    """Compute lagged Donchian upper channel: max(high[t-period : t-1])."""
    if period < 1:
        raise InvalidDomainValueError(f"donchian_upper period must be >= 1; got {period}")
    return high.astype("float64").shift(1).rolling(window=period, min_periods=period).max()


def donchian_lower(low: pd.Series[float], period: int = 10) -> pd.Series[float]:
    """Compute lagged Donchian lower channel: min(low[t-period : t-1])."""
    if period < 1:
        raise InvalidDomainValueError(f"donchian_lower period must be >= 1; got {period}")
    return low.astype("float64").shift(1).rolling(window=period, min_periods=period).min()
