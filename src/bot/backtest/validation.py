"""In-sample/out-of-sample split, walk-forward, and parameter sensitivity validation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

import pandas as pd

from bot.backtest.metrics import PerformanceMetrics
from bot.backtest.simulator import BacktestResult, BacktestSimulator
from bot.config import BotConfig
from bot.domain import MarketRules, Symbol, ensure_utc


@dataclass(frozen=True, slots=True)
class SplitValidationResult:
    """Comparison of In-Sample vs. Out-of-Sample backtest runs."""

    split_ts: datetime
    in_sample: BacktestResult
    out_of_sample: BacktestResult


@dataclass(frozen=True, slots=True)
class WalkForwardWindow:
    """Single rolling walk-forward evaluation window."""

    window_index: int
    start_ts: datetime
    end_ts: datetime
    metrics: PerformanceMetrics


@dataclass(frozen=True, slots=True)
class SensitivityPoint:
    """Single point on the +/-20% parameter sensitivity surface."""

    donchian_entry_period: int
    donchian_exit_period: int
    ema_fast_period: int
    ema_slow_period: int
    atr_initial_stop_mult: Decimal
    sharpe_ratio: float
    profit_factor: float
    max_drawdown_pct: float
    total_return_pct: float
    trade_count: int


@dataclass(frozen=True, slots=True)
class SensitivitySummary:
    """Summary of parameter plateau robustness."""

    points: tuple[SensitivityPoint, ...]
    profitable_fraction: float
    sharpe_above_0_8_fraction: float


def run_is_oos_split(
    config: BotConfig,
    candles_by_symbol: Mapping[Symbol, pd.DataFrame],
    *,
    split_ts: datetime,
    market_rules: Mapping[Symbol, MarketRules] | None = None,
) -> SplitValidationResult:
    """Run separate In-Sample (<= split_ts) and Out-of-Sample (> split_ts) backtests."""
    utc_split = ensure_utc(split_ts)
    sim = BacktestSimulator(config, market_rules=market_rules)
    is_result = sim.run(candles_by_symbol, end_ts=utc_split)
    oos_start = utc_split + timedelta(microseconds=1)
    oos_result = sim.run(candles_by_symbol, start_ts=oos_start)
    return SplitValidationResult(
        split_ts=utc_split,
        in_sample=is_result,
        out_of_sample=oos_result,
    )


def run_walk_forward(
    config: BotConfig,
    candles_by_symbol: Mapping[Symbol, pd.DataFrame],
    *,
    window_days: int = 365,
    step_days: int = 180,
    market_rules: Mapping[Symbol, MarketRules] | None = None,
) -> list[WalkForwardWindow]:
    """Evaluate strategy across rolling calendar windows."""
    if window_days <= 0 or step_days <= 0:
        raise ValueError("window_days and step_days must be > 0")

    all_ts: list[datetime] = []
    for df in candles_by_symbol.values():
        if not df.empty:
            ts_series = pd.to_datetime(df["timestamp"], utc=True)
            all_ts.append(ts_series.min().to_pydatetime())
            all_ts.append(ts_series.max().to_pydatetime())
    if not all_ts:
        return []

    first_ts = min(all_ts)
    last_ts = max(all_ts)
    warmup_offset = timedelta(hours=4 * config.strategy.warmup_bars)
    cursor = first_ts + warmup_offset
    window_delta = timedelta(days=window_days)
    step_delta = timedelta(days=step_days)

    sim = BacktestSimulator(config, market_rules=market_rules)
    windows: list[WalkForwardWindow] = []
    idx = 0
    while cursor < last_ts:
        w_end = min(last_ts, cursor + window_delta)
        res = sim.run(candles_by_symbol, start_ts=cursor, end_ts=w_end)
        windows.append(
            WalkForwardWindow(
                window_index=idx,
                start_ts=cursor,
                end_ts=w_end,
                metrics=res.metrics,
            )
        )
        idx += 1
        if w_end >= last_ts:
            break
        cursor += step_delta
    return windows


def run_parameter_sensitivity(
    config: BotConfig,
    candles_by_symbol: Mapping[Symbol, pd.DataFrame],
    *,
    market_rules: Mapping[Symbol, MarketRules] | None = None,
) -> SensitivitySummary:
    """Sweep core parameters +/-20% around baseline to verify a stable plateau."""
    base_s = config.strategy
    base_r = config.risk

    entry_grid = sorted({max(2, round(base_s.donchian_entry_period * f)) for f in (0.8, 1.0, 1.2)})
    exit_grid = sorted({max(2, round(base_s.donchian_exit_period * f)) for f in (0.8, 1.0, 1.2)})
    stop_grid = [
        (base_r.atr_initial_stop_mult * Decimal("0.8")).quantize(Decimal("0.1")),
        base_r.atr_initial_stop_mult,
        (base_r.atr_initial_stop_mult * Decimal("1.2")).quantize(Decimal("0.1")),
    ]

    points: list[SensitivityPoint] = []
    for dc_in in entry_grid:
        for dc_out in exit_grid:
            for stop_mult in stop_grid:
                mod_cfg = config.model_copy(
                    update={
                        "strategy": base_s.model_copy(
                            update={
                                "donchian_entry_period": dc_in,
                                "donchian_exit_period": dc_out,
                            }
                        ),
                        "risk": base_r.model_copy(update={"atr_initial_stop_mult": stop_mult}),
                    }
                )
                res = BacktestSimulator(mod_cfg, market_rules=market_rules).run(candles_by_symbol)
                m = res.metrics
                points.append(
                    SensitivityPoint(
                        donchian_entry_period=dc_in,
                        donchian_exit_period=dc_out,
                        ema_fast_period=base_s.ema_fast_period,
                        ema_slow_period=base_s.ema_slow_period,
                        atr_initial_stop_mult=stop_mult,
                        sharpe_ratio=m.sharpe_ratio,
                        profit_factor=m.profit_factor,
                        max_drawdown_pct=m.max_drawdown_pct,
                        total_return_pct=m.total_return_pct,
                        trade_count=m.trade_count,
                    )
                )

    total = len(points)
    profitable_frac = (
        sum(1 for pt in points if pt.total_return_pct > 0) / total if total > 0 else 0.0
    )
    sharpe_frac = sum(1 for pt in points if pt.sharpe_ratio >= 0.8) / total if total > 0 else 0.0
    return SensitivitySummary(
        points=tuple(points),
        profitable_fraction=profitable_frac,
        sharpe_above_0_8_fraction=sharpe_frac,
    )
