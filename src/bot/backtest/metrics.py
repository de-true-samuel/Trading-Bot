"""Performance metrics, trade records, benchmark math, and promotion gate checks."""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import pandas as pd

from bot.domain import Symbol

_BARS_PER_YEAR_4H = 365 * 6  # 2,190 4h bars per 365-day crypto year


@dataclass(frozen=True, slots=True)
class BacktestTrade:
    """Completed round-trip spot trade record."""

    symbol: Symbol
    entry_ts: datetime
    exit_ts: datetime
    entry_price: Decimal
    exit_price: Decimal
    qty: Decimal
    gross_pnl_usdt: Decimal
    fees_usdt: Decimal
    net_pnl_usdt: Decimal
    return_pct: Decimal
    holding_bars: int
    exit_reason: str


@dataclass(frozen=True, slots=True)
class EquityPoint:
    """Single bar-close portfolio equity snapshot."""

    timestamp: datetime
    equity_usdt: Decimal
    cash_usdt: Decimal
    deployed_usdt: Decimal
    drawdown_pct: Decimal
    open_positions: int


@dataclass(frozen=True, slots=True)
class BenchmarkStats:
    """50/50 equal-weight buy-and-hold benchmark metrics over the same period."""

    total_return_pct: float
    cagr: float
    max_drawdown_pct: float
    calmar_ratio: float


@dataclass(frozen=True, slots=True)
class PerformanceMetrics:
    """Full quantitative backtest evaluation summary and promotion gate status."""

    start_ts: datetime
    end_ts: datetime
    duration_days: float
    bars_evaluated: int
    initial_equity_usdt: Decimal
    final_equity_usdt: Decimal
    total_return_pct: float
    cagr: float
    sharpe_ratio: float
    sortino_ratio: float
    calmar_ratio: float
    max_drawdown_pct: float
    max_drawdown_duration_bars: int
    trade_count: int
    win_rate: float
    profit_factor: float
    expectancy_usdt: float
    avg_trade_return_pct: float
    time_in_market_pct: float
    total_fees_usdt: Decimal
    benchmark: BenchmarkStats | None
    gate_passed: bool
    gate_failures: tuple[str, ...]


def _max_drawdown_and_duration(equities: Sequence[float]) -> tuple[float, int]:
    if not equities:
        return 0.0, 0
    hwm = equities[0]
    max_dd = 0.0
    cur_dur = 0
    max_dur = 0
    for eq in equities:
        if eq >= hwm:
            hwm = eq
            cur_dur = 0
        else:
            cur_dur += 1
            max_dur = max(max_dur, cur_dur)
            dd = (hwm - eq) / hwm if hwm > 0 else 0.0
            max_dd = max(max_dd, dd)
    return max_dd, max_dur


def compute_benchmark_50_50(
    bars_by_symbol: dict[Symbol, pd.DataFrame],
    timestamps: Sequence[datetime],
) -> BenchmarkStats | None:
    """Compute equal-weight buy-and-hold benchmark across available universe symbols."""
    if len(timestamps) < 2 or not bars_by_symbol:
        return None

    ts_index = pd.DatetimeIndex(list(timestamps))
    norm_curves: list[pd.Series[float]] = []
    for df in bars_by_symbol.values():
        if df.empty:
            continue
        series = df.set_index("timestamp")["close"].astype("float64")
        aligned = series.reindex(ts_index).ffill().bfill()
        first = float(aligned.iloc[0])
        if first <= 0 or math.isnan(first):
            continue
        norm_curves.append(aligned / first)

    if not norm_curves:
        return None

    combined = sum(norm_curves) / len(norm_curves)
    assert isinstance(combined, pd.Series)
    vals = [float(v) for v in combined.to_list()]
    total_ret = vals[-1] - 1.0
    duration_days = max((timestamps[-1] - timestamps[0]).total_seconds() / 86400.0, 1e-9)
    years = duration_days / 365.0
    cagr = (vals[-1] ** (1.0 / years) - 1.0) if years > 0 and vals[-1] > 0 else -1.0
    max_dd, _ = _max_drawdown_and_duration(vals)
    calmar = (cagr / max_dd) if max_dd > 0 else (math.inf if cagr > 0 else 0.0)
    return BenchmarkStats(
        total_return_pct=total_ret,
        cagr=cagr,
        max_drawdown_pct=max_dd,
        calmar_ratio=calmar,
    )


def evaluate_promotion_gate(
    *,
    sharpe_ratio: float,
    profit_factor: float,
    max_drawdown_pct: float,
    calmar_ratio: float,
    trade_count: int,
    benchmark: BenchmarkStats | None,
) -> tuple[bool, tuple[str, ...]]:
    """Evaluate quantitative go-live criteria per SPECIFICATION.md §7.5."""
    failures: list[str] = []
    if sharpe_ratio < 1.0:
        failures.append(f"sharpe {sharpe_ratio:.2f} < 1.00")
    if profit_factor < 1.3:
        failures.append(f"profit_factor {profit_factor:.2f} < 1.30")
    if max_drawdown_pct > 0.25:
        failures.append(f"max_drawdown {max_drawdown_pct:.2%} > 25.0%")
    if trade_count < 100:
        failures.append(f"trade_count {trade_count} < 100")
    if benchmark is not None and calmar_ratio <= benchmark.calmar_ratio:
        failures.append(
            f"calmar {calmar_ratio:.2f} <= benchmark_50_50 {benchmark.calmar_ratio:.2f}"
        )
    return len(failures) == 0, tuple(failures)


def compute_metrics(
    *,
    equity_curve: Sequence[EquityPoint],
    trades: Sequence[BacktestTrade],
    initial_equity: Decimal,
    total_fees_usdt: Decimal,
    benchmark: BenchmarkStats | None = None,
) -> PerformanceMetrics:
    """Compute portfolio and trade-level performance statistics."""
    if not equity_curve:
        raise ValueError("equity_curve cannot be empty")

    start_ts = equity_curve[0].timestamp
    end_ts = equity_curve[-1].timestamp
    duration_days = max((end_ts - start_ts).total_seconds() / 86400.0, 0.0)
    final_eq = equity_curve[-1].equity_usdt
    init_f = float(initial_equity)
    final_f = float(final_eq)
    total_ret = (final_f / init_f) - 1.0 if init_f > 0 else 0.0

    years = duration_days / 365.0
    if years > 0 and final_f > 0 and init_f > 0:
        cagr = (final_f / init_f) ** (1.0 / years) - 1.0
    else:
        cagr = 0.0

    eq_floats = [float(pt.equity_usdt) for pt in equity_curve]
    max_dd, max_dd_dur = _max_drawdown_and_duration(eq_floats)

    returns: list[float] = []
    for prev_eq, cur_eq in itertools.pairwise(eq_floats):
        returns.append((cur_eq / prev_eq) - 1.0 if prev_eq > 0 else 0.0)

    if len(returns) >= 2:
        mean_r = sum(returns) / len(returns)
        var_r = sum((r - mean_r) ** 2 for r in returns) / (len(returns) - 1)
        std_r = math.sqrt(var_r)
        sharpe = (mean_r / std_r) * math.sqrt(_BARS_PER_YEAR_4H) if std_r > 0 else 0.0

        downside_sq = [min(0.0, r) ** 2 for r in returns]
        down_dev = math.sqrt(sum(downside_sq) / len(returns))
        sortino = (mean_r / down_dev) * math.sqrt(_BARS_PER_YEAR_4H) if down_dev > 0 else 0.0
    else:
        sharpe = 0.0
        sortino = 0.0

    calmar = (cagr / max_dd) if max_dd > 0 else (math.inf if cagr > 0 else 0.0)

    trade_count = len(trades)
    if trade_count > 0:
        wins = [float(t.net_pnl_usdt) for t in trades if t.net_pnl_usdt > 0]
        losses = [abs(float(t.net_pnl_usdt)) for t in trades if t.net_pnl_usdt < 0]
        win_rate = len(wins) / trade_count
        gross_wins = sum(wins)
        gross_losses = sum(losses)
        profit_factor = (
            gross_wins / gross_losses if gross_losses > 0 else (math.inf if gross_wins > 0 else 0.0)
        )
        expectancy = sum(float(t.net_pnl_usdt) for t in trades) / trade_count
        avg_trade_ret = sum(float(t.return_pct) for t in trades) / trade_count
    else:
        win_rate = 0.0
        profit_factor = 0.0
        expectancy = 0.0
        avg_trade_ret = 0.0

    in_market_bars = sum(1 for pt in equity_curve if pt.open_positions > 0)
    time_in_market = in_market_bars / len(equity_curve)

    gate_ok, gate_failures = evaluate_promotion_gate(
        sharpe_ratio=sharpe,
        profit_factor=profit_factor,
        max_drawdown_pct=max_dd,
        calmar_ratio=calmar,
        trade_count=trade_count,
        benchmark=benchmark,
    )

    return PerformanceMetrics(
        start_ts=start_ts,
        end_ts=end_ts,
        duration_days=duration_days,
        bars_evaluated=len(equity_curve),
        initial_equity_usdt=initial_equity,
        final_equity_usdt=final_eq,
        total_return_pct=total_ret,
        cagr=cagr,
        sharpe_ratio=sharpe,
        sortino_ratio=sortino,
        calmar_ratio=calmar,
        max_drawdown_pct=max_dd,
        max_drawdown_duration_bars=max_dd_dur,
        trade_count=trade_count,
        win_rate=win_rate,
        profit_factor=profit_factor,
        expectancy_usdt=expectancy,
        avg_trade_return_pct=avg_trade_ret,
        time_in_market_pct=time_in_market,
        total_fees_usdt=total_fees_usdt,
        benchmark=benchmark,
        gate_passed=gate_ok,
        gate_failures=gate_failures,
    )
