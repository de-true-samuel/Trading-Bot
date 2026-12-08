from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pandas as pd

from bot.backtest import BacktestSimulator
from bot.backtest.simulator import _precompute_snapshots
from bot.config import BotConfig
from bot.data import candles_to_dataframe
from bot.domain import Candle, Symbol, Timeframe
from bot.strategy import MarketView, TrendFollowingStrategy

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")


def _synthetic_cycle_df(
    *,
    warmup: int = 260,
    rally: int = 25,
    crash: int = 10,
    gap_crash: bool = False,
) -> pd.DataFrame:
    candles: list[Candle] = []
    idx = 0
    # Gentle uptrend so EMA50 > EMA200
    for i in range(warmup):
        px = 100.0 + (0.2 * i)
        candles.append(
            Candle(
                symbol=_BTC,
                timeframe=Timeframe.H4,
                timestamp=_T0 + timedelta(hours=4 * idx),
                open=Decimal(f"{px - 0.1:.4f}"),
                high=Decimal(f"{px + 0.5:.4f}"),
                low=Decimal(f"{px - 0.5:.4f}"),
                close=Decimal(f"{px:.4f}"),
                volume=Decimal("100"),
            )
        )
        idx += 1

    # Breakout & sustained rally
    last_close = float(candles[-1].close)
    for _ in range(rally):
        o = last_close + 0.5
        c = last_close + 3.0
        candles.append(
            Candle(
                symbol=_BTC,
                timeframe=Timeframe.H4,
                timestamp=_T0 + timedelta(hours=4 * idx),
                open=Decimal(f"{o:.4f}"),
                high=Decimal(f"{c + 1.0:.4f}"),
                low=Decimal(f"{o - 0.5:.4f}"),
                close=Decimal(f"{c:.4f}"),
                volume=Decimal("200"),
            )
        )
        last_close = c
        idx += 1

    # Sharp reversal triggering trailing/intrabar stop
    for j in range(crash):
        drop = 25.0 if (gap_crash and j == 0) else 6.0
        o = max(10.0, last_close - (drop * 0.5))
        c = max(8.0, last_close - drop)
        low_px = max(5.0, c - 3.0)
        candles.append(
            Candle(
                symbol=_BTC,
                timeframe=Timeframe.H4,
                timestamp=_T0 + timedelta(hours=4 * idx),
                open=Decimal(f"{o:.4f}"),
                high=Decimal(f"{max(o, c) + 0.5:.4f}"),
                low=Decimal(f"{low_px:.4f}"),
                close=Decimal(f"{c:.4f}"),
                volume=Decimal("300"),
            )
        )
        last_close = c
        idx += 1

    return candles_to_dataframe(candles)


def test_precomputed_snapshots_match_bar_by_bar_market_view() -> None:
    cfg = BotConfig(mode="backtest")
    df = _synthetic_cycle_df(warmup=265, rally=10, crash=5)
    pre = _precompute_snapshots(df, cfg)
    strat = TrendFollowingStrategy(cfg.strategy)

    # Sample several timestamps across the active window and verify exact equality
    for pos_idx in (249, 260, 270, len(df) - 1):
        ts = df["timestamp"].iloc[pos_idx].to_pydatetime().astimezone(UTC)
        view = MarketView.from_dataframe(_BTC, Timeframe.H4, df, ts)
        snap = strat.compute_indicators(view)
        assert snap == pre[ts]


def test_simulator_next_open_fills_intrabar_stop_and_determinism() -> None:
    cfg = BotConfig(mode="backtest")
    df = _synthetic_cycle_df(warmup=260, rally=20, crash=8, gap_crash=True)
    sim = BacktestSimulator(cfg)

    res_a = sim.run({_BTC: df})
    res_b = sim.run({_BTC: df})

    assert res_a.config_hash == res_b.config_hash
    assert res_a.trades == res_b.trades
    assert res_a.equity_curve == res_b.equity_curve
    assert len(res_a.trades) >= 1
    assert any(t.exit_reason in {"INTRABAR_STOP", "DONCHIAN_EXIT"} for t in res_a.trades)
    assert res_a.metrics.total_fees_usdt > Decimal("0")


def test_simulator_kill_switch_halts_on_severe_drawdown() -> None:
    cfg = BotConfig(mode="backtest")
    # Allow aggressive sizing to test portfolio -15% drawdown kill-switch cleanly
    aggressive = cfg.model_copy(
        update={
            "risk": cfg.risk.model_copy(
                update={
                    "risk_per_trade_pct": Decimal("0.05"),
                    "max_position_notional_pct": Decimal("0.90"),
                    "atr_initial_stop_mult": Decimal("5.0"),
                    "atr_trailing_stop_mult": Decimal("5.0"),
                }
            )
        }
    )
    df = _synthetic_cycle_df(warmup=260, rally=15, crash=12, gap_crash=True)
    res = BacktestSimulator(aggressive).run({_BTC: df})
    assert len(res.trades) >= 1
    assert res.equity_curve[-1].open_positions == 0
