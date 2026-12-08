"""Event-driven backtesting, validation splits, sensitivity sweeps, and reporting."""

from __future__ import annotations

from bot.backtest.metrics import (
    BacktestTrade,
    BenchmarkStats,
    EquityPoint,
    PerformanceMetrics,
    compute_benchmark_50_50,
    compute_metrics,
    evaluate_promotion_gate,
)
from bot.backtest.report import (
    format_markdown_summary,
    metrics_to_dict,
    write_backtest_artifacts,
    write_validation_artifacts,
)
from bot.backtest.simulator import BacktestResult, BacktestSimulator, default_bybit_spot_rules
from bot.backtest.validation import (
    SensitivityPoint,
    SensitivitySummary,
    SplitValidationResult,
    WalkForwardWindow,
    run_is_oos_split,
    run_parameter_sensitivity,
    run_walk_forward,
)

__all__ = [
    "BacktestResult",
    "BacktestSimulator",
    "BacktestTrade",
    "BenchmarkStats",
    "EquityPoint",
    "PerformanceMetrics",
    "SensitivityPoint",
    "SensitivitySummary",
    "SplitValidationResult",
    "WalkForwardWindow",
    "compute_benchmark_50_50",
    "compute_metrics",
    "default_bybit_spot_rules",
    "evaluate_promotion_gate",
    "format_markdown_summary",
    "metrics_to_dict",
    "run_is_oos_split",
    "run_parameter_sensitivity",
    "run_walk_forward",
    "write_backtest_artifacts",
    "write_validation_artifacts",
]
