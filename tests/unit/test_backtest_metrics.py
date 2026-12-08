from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.backtest import (
    BacktestTrade,
    BenchmarkStats,
    EquityPoint,
    compute_metrics,
    evaluate_promotion_gate,
)
from bot.domain import Symbol

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")


def test_compute_metrics_and_promotion_gate() -> None:
    curve = [
        EquityPoint(_T0, Decimal("10000"), Decimal("10000"), Decimal("0"), Decimal("0"), 0),
        EquityPoint(
            _T0 + timedelta(days=10),
            Decimal("11000"),
            Decimal("6000"),
            Decimal("5000"),
            Decimal("0"),
            1,
        ),
        EquityPoint(
            _T0 + timedelta(days=20),
            Decimal("9900"),
            Decimal("4900"),
            Decimal("5000"),
            Decimal("0.10"),
            1,
        ),
        EquityPoint(
            _T0 + timedelta(days=30),
            Decimal("12000"),
            Decimal("12000"),
            Decimal("0"),
            Decimal("0"),
            0,
        ),
    ]
    trades = [
        BacktestTrade(
            symbol=_BTC,
            entry_ts=_T0,
            exit_ts=_T0 + timedelta(days=10),
            entry_price=Decimal("50000"),
            exit_price=Decimal("55000"),
            qty=Decimal("0.1"),
            gross_pnl_usdt=Decimal("500"),
            fees_usdt=Decimal("10"),
            net_pnl_usdt=Decimal("490"),
            return_pct=Decimal("0.098"),
            holding_bars=60,
            exit_reason="DONCHIAN_EXIT",
        ),
        BacktestTrade(
            symbol=_BTC,
            entry_ts=_T0 + timedelta(days=12),
            exit_ts=_T0 + timedelta(days=20),
            entry_price=Decimal("55000"),
            exit_price=Decimal("53000"),
            qty=Decimal("0.1"),
            gross_pnl_usdt=Decimal("-200"),
            fees_usdt=Decimal("10"),
            net_pnl_usdt=Decimal("-210"),
            return_pct=Decimal("-0.038"),
            holding_bars=48,
            exit_reason="INTRABAR_STOP",
        ),
    ]

    metrics = compute_metrics(
        equity_curve=curve,
        trades=trades,
        initial_equity=Decimal("10000"),
        total_fees_usdt=Decimal("20"),
    )
    assert metrics.final_equity_usdt == Decimal("12000")
    assert metrics.total_return_pct == pytest.approx(0.20)
    assert metrics.max_drawdown_pct == pytest.approx(0.10)
    assert metrics.max_drawdown_duration_bars == 1
    assert metrics.trade_count == 2
    assert metrics.win_rate == pytest.approx(0.5)
    assert metrics.profit_factor == pytest.approx(490.0 / 210.0)
    assert metrics.expectancy_usdt == pytest.approx(140.0)
    assert metrics.time_in_market_pct == pytest.approx(0.5)
    assert metrics.gate_passed is False  # trade_count < 100

    bench = BenchmarkStats(0.5, 0.2, 0.4, 0.5)
    ok, failures = evaluate_promotion_gate(
        sharpe_ratio=1.4,
        profit_factor=1.6,
        max_drawdown_pct=0.18,
        calmar_ratio=1.2,
        trade_count=120,
        benchmark=bench,
    )
    assert ok is True
    assert failures == ()

    bad, bad_failures = evaluate_promotion_gate(
        sharpe_ratio=0.7,
        profit_factor=1.1,
        max_drawdown_pct=0.30,
        calmar_ratio=0.4,
        trade_count=50,
        benchmark=bench,
    )
    assert bad is False
    assert len(bad_failures) == 5
    assert math.isfinite(metrics.sharpe_ratio)
