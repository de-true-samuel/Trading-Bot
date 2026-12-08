"""Backtest artifact export (trades.csv, equity_curve.parquet, metrics.json, summary.md)."""

from __future__ import annotations

import csv
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from bot.backtest.metrics import PerformanceMetrics
from bot.backtest.simulator import BacktestResult
from bot.backtest.validation import (
    SensitivitySummary,
    SplitValidationResult,
    WalkForwardWindow,
)


def metrics_to_dict(metrics: PerformanceMetrics, *, config_hash: str) -> dict[str, Any]:
    """Convert PerformanceMetrics into a JSON-serializable summary dictionary."""
    bench = (
        {
            "total_return_pct": round(metrics.benchmark.total_return_pct, 6),
            "cagr": round(metrics.benchmark.cagr, 6),
            "max_drawdown_pct": round(metrics.benchmark.max_drawdown_pct, 6),
            "calmar_ratio": round(metrics.benchmark.calmar_ratio, 4),
        }
        if metrics.benchmark is not None
        else None
    )
    return {
        "config_hash": config_hash,
        "start_ts": metrics.start_ts.isoformat(),
        "end_ts": metrics.end_ts.isoformat(),
        "duration_days": round(metrics.duration_days, 2),
        "bars_evaluated": metrics.bars_evaluated,
        "initial_equity_usdt": str(metrics.initial_equity_usdt),
        "final_equity_usdt": str(round(metrics.final_equity_usdt, 4)),
        "total_return_pct": round(metrics.total_return_pct, 6),
        "cagr": round(metrics.cagr, 6),
        "sharpe_ratio": round(metrics.sharpe_ratio, 4),
        "sortino_ratio": round(metrics.sortino_ratio, 4),
        "calmar_ratio": round(metrics.calmar_ratio, 4),
        "max_drawdown_pct": round(metrics.max_drawdown_pct, 6),
        "max_drawdown_duration_bars": metrics.max_drawdown_duration_bars,
        "trade_count": metrics.trade_count,
        "win_rate": round(metrics.win_rate, 4),
        "profit_factor": round(metrics.profit_factor, 4),
        "expectancy_usdt": round(metrics.expectancy_usdt, 4),
        "avg_trade_return_pct": round(metrics.avg_trade_return_pct, 6),
        "time_in_market_pct": round(metrics.time_in_market_pct, 4),
        "total_fees_usdt": str(round(metrics.total_fees_usdt, 4)),
        "benchmark_50_50": bench,
        "gate_passed": metrics.gate_passed,
        "gate_failures": list(metrics.gate_failures),
    }


def format_markdown_summary(result: BacktestResult) -> str:
    """Format a concise Markdown report for the backtest run."""
    m = result.metrics
    gate_badge = "PASS" if m.gate_passed else "FAIL"
    lines = [
        "# Backtest Report",
        "",
        f"- **Config Hash:** `{result.config_hash}`",
        (
            f"- **Window:** `{m.start_ts.isoformat()}` -> `{m.end_ts.isoformat()}` "
            f"({m.duration_days:.1f} days, {m.bars_evaluated} bars)"
        ),
        f"- **Promotion Gate:** **{gate_badge}**",
        "",
        "## Portfolio Performance",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Initial Equity (USDT) | {m.initial_equity_usdt:,.2f} |",
        f"| Final Equity (USDT) | {m.final_equity_usdt:,.2f} |",
        f"| Total Return | {m.total_return_pct:.2%} |",
        f"| CAGR | {m.cagr:.2%} |",
        f"| Sharpe Ratio | {m.sharpe_ratio:.2f} |",
        f"| Sortino Ratio | {m.sortino_ratio:.2f} |",
        f"| Calmar Ratio | {m.calmar_ratio:.2f} |",
        f"| Max Drawdown | {m.max_drawdown_pct:.2%} ({m.max_drawdown_duration_bars} bars) |",
        f"| Trades | {m.trade_count} |",
        f"| Win Rate | {m.win_rate:.2%} |",
        f"| Profit Factor | {m.profit_factor:.2f} |",
        f"| Expectancy (USDT/trade) | {m.expectancy_usdt:,.2f} |",
        f"| Time in Market | {m.time_in_market_pct:.2%} |",
        f"| Total Fees (USDT) | {m.total_fees_usdt:,.2f} |",
    ]
    if m.benchmark is not None:
        b = m.benchmark
        lines.extend(
            [
                "",
                "## Benchmark (50/50 Buy & Hold)",
                "",
                f"- **Total Return:** {b.total_return_pct:.2%}",
                f"- **CAGR:** {b.cagr:.2%}",
                f"- **Max Drawdown:** {b.max_drawdown_pct:.2%}",
                f"- **Calmar Ratio:** {b.calmar_ratio:.2f}",
            ]
        )
    if m.gate_failures:
        lines.extend(["", "## Gate Failures", ""])
        for reason in m.gate_failures:
            lines.append(f"- {reason}")
    return "\n".join(lines) + "\n"


def write_backtest_artifacts(result: BacktestResult, out_dir: Path) -> Path:
    """Persist trades.csv, equity_curve.parquet, metrics.json, and summary.md."""
    out_dir.mkdir(parents=True, exist_ok=True)

    trades_path = out_dir / "trades.csv"
    with trades_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "symbol",
                "entry_ts",
                "exit_ts",
                "entry_price",
                "exit_price",
                "qty",
                "gross_pnl_usdt",
                "fees_usdt",
                "net_pnl_usdt",
                "return_pct",
                "holding_bars",
                "exit_reason",
            ]
        )
        for tr in result.trades:
            writer.writerow(
                [
                    tr.symbol.value,
                    tr.entry_ts.isoformat(),
                    tr.exit_ts.isoformat(),
                    str(tr.entry_price),
                    str(tr.exit_price),
                    str(tr.qty),
                    str(tr.gross_pnl_usdt),
                    str(tr.fees_usdt),
                    str(tr.net_pnl_usdt),
                    str(tr.return_pct),
                    tr.holding_bars,
                    tr.exit_reason,
                ]
            )

    eq_df = pd.DataFrame(
        [
            {
                "timestamp": pt.timestamp,
                "equity_usdt": float(pt.equity_usdt),
                "cash_usdt": float(pt.cash_usdt),
                "deployed_usdt": float(pt.deployed_usdt),
                "drawdown_pct": float(pt.drawdown_pct),
                "open_positions": pt.open_positions,
            }
            for pt in result.equity_curve
        ]
    )
    eq_df["timestamp"] = pd.to_datetime(eq_df["timestamp"], utc=True)
    eq_df.to_parquet(out_dir / "equity_curve.parquet", index=False)

    metrics_payload = metrics_to_dict(result.metrics, config_hash=result.config_hash)
    (out_dir / "metrics.json").write_text(
        json.dumps(metrics_payload, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    (out_dir / "summary.md").write_text(
        format_markdown_summary(result),
        encoding="utf-8",
    )
    return out_dir


def write_validation_artifacts(
    *,
    split_result: SplitValidationResult,
    walk_forward: Sequence[WalkForwardWindow],
    sensitivity: SensitivitySummary,
    out_dir: Path,
) -> Path:
    """Persist IS/OOS split, walk-forward, and parameter sensitivity validation reports."""
    out_dir.mkdir(parents=True, exist_ok=True)
    is_m = split_result.in_sample.metrics
    oos_m = split_result.out_of_sample.metrics

    payload = {
        "split_ts": split_result.split_ts.isoformat(),
        "in_sample": metrics_to_dict(is_m, config_hash=split_result.in_sample.config_hash),
        "out_of_sample": metrics_to_dict(oos_m, config_hash=split_result.out_of_sample.config_hash),
        "walk_forward": [
            {
                "window_index": w.window_index,
                "start_ts": w.start_ts.isoformat(),
                "end_ts": w.end_ts.isoformat(),
                "total_return_pct": round(w.metrics.total_return_pct, 6),
                "sharpe_ratio": round(w.metrics.sharpe_ratio, 4),
                "max_drawdown_pct": round(w.metrics.max_drawdown_pct, 6),
                "profit_factor": round(w.metrics.profit_factor, 4),
                "trade_count": w.metrics.trade_count,
            }
            for w in walk_forward
        ],
        "sensitivity": {
            "profitable_fraction": round(sensitivity.profitable_fraction, 4),
            "sharpe_above_0_8_fraction": round(sensitivity.sharpe_above_0_8_fraction, 4),
            "points": [
                {
                    "donchian_entry_period": pt.donchian_entry_period,
                    "donchian_exit_period": pt.donchian_exit_period,
                    "atr_initial_stop_mult": str(pt.atr_initial_stop_mult),
                    "sharpe_ratio": round(pt.sharpe_ratio, 4),
                    "profit_factor": round(pt.profit_factor, 4),
                    "max_drawdown_pct": round(pt.max_drawdown_pct, 6),
                    "total_return_pct": round(pt.total_return_pct, 6),
                    "trade_count": pt.trade_count,
                }
                for pt in sensitivity.points
            ],
        },
    }
    (out_dir / "validation.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True),
        encoding="utf-8",
    )

    lines = [
        "# Strategy Validation Report",
        "",
        f"- **IS / OOS Split:** `{split_result.split_ts.isoformat()}`",
        "",
        "## In-Sample vs Out-of-Sample",
        "",
        "| Segment | Return | CAGR | Sharpe | Calmar | Max DD | Profit Factor | Trades |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        (
            f"| In-Sample | {is_m.total_return_pct:.2%} | {is_m.cagr:.2%} | "
            f"{is_m.sharpe_ratio:.2f} | {is_m.calmar_ratio:.2f} | "
            f"{is_m.max_drawdown_pct:.2%} | {is_m.profit_factor:.2f} | {is_m.trade_count} |"
        ),
        (
            f"| Out-of-Sample | {oos_m.total_return_pct:.2%} | {oos_m.cagr:.2%} | "
            f"{oos_m.sharpe_ratio:.2f} | {oos_m.calmar_ratio:.2f} | "
            f"{oos_m.max_drawdown_pct:.2%} | {oos_m.profit_factor:.2f} | {oos_m.trade_count} |"
        ),
        "",
        "## Rolling Walk-Forward Windows",
        "",
        "| Window | Start | End | Return | Sharpe | Max DD | PF | Trades |",
        "| ---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for w in walk_forward:
        lines.append(
            f"| {w.window_index} | {w.start_ts.date().isoformat()} | "
            f"{w.end_ts.date().isoformat()} | {w.metrics.total_return_pct:.2%} | "
            f"{w.metrics.sharpe_ratio:.2f} | {w.metrics.max_drawdown_pct:.2%} | "
            f"{w.metrics.profit_factor:.2f} | {w.metrics.trade_count} |"
        )
    lines.extend(
        [
            "",
            "## Parameter Sensitivity (±20% Plateau)",
            "",
            f"- **Grid Points:** {len(sensitivity.points)}",
            f"- **Profitable Fraction:** {sensitivity.profitable_fraction:.1%}",
            f"- **Sharpe >= 0.8 Fraction:** {sensitivity.sharpe_above_0_8_fraction:.1%}",
            "",
            "| Entry | Exit | StopMult | Return | Sharpe | Max DD | PF | Trades |",
            "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for pt in sensitivity.points:
        lines.append(
            f"| {pt.donchian_entry_period} | {pt.donchian_exit_period} | "
            f"{pt.atr_initial_stop_mult} | {pt.total_return_pct:.2%} | "
            f"{pt.sharpe_ratio:.2f} | {pt.max_drawdown_pct:.2%} | "
            f"{pt.profit_factor:.2f} | {pt.trade_count} |"
        )
    (out_dir / "validation.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_dir
