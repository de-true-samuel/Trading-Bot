from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pandas as pd
from typer.testing import CliRunner

from bot.backtest import (
    BacktestSimulator,
    run_is_oos_split,
    run_parameter_sensitivity,
    run_walk_forward,
    write_backtest_artifacts,
)
from bot.cli import app
from bot.config import BotConfig
from bot.data import ParquetCandleStore, candles_to_dataframe
from bot.domain import Candle, Symbol, Timeframe

_T0 = datetime(2023, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")
_ETH = Symbol.parse("ETH/USDT")


def _build_multi_regime_df(symbol: Symbol, *, start_px: float, bars: int = 900) -> pd.DataFrame:
    candles: list[Candle] = []
    px = start_px
    for i in range(bars):
        # Oscillating macro trend with breakouts and pullbacks
        phase = i % 180
        delta = 0.004 if phase < 120 else -0.005
        px = max(10.0, px * (1.0 + delta))
        o = px * 0.998
        c = px
        h = max(o, c) * 1.003
        low_px = min(o, c) * 0.997
        candles.append(
            Candle(
                symbol=symbol,
                timeframe=Timeframe.H4,
                timestamp=_T0 + timedelta(hours=4 * i),
                open=Decimal(f"{o:.4f}"),
                high=Decimal(f"{h:.4f}"),
                low=Decimal(f"{low_px:.4f}"),
                close=Decimal(f"{c:.4f}"),
                volume=Decimal("100"),
            )
        )
    return candles_to_dataframe(candles)


def test_validation_splits_artifacts_and_cli_backtest(tmp_path: Path) -> None:
    btc_df = _build_multi_regime_df(_BTC, start_px=20000.0, bars=1200)
    eth_df = _build_multi_regime_df(_ETH, start_px=1500.0, bars=1200)
    data_map = {_BTC: btc_df, _ETH: eth_df}

    cfg = BotConfig(mode="backtest")
    sim_res = BacktestSimulator(cfg).run(data_map)
    assert len(sim_res.equity_curve) == 1200

    out_dir = write_backtest_artifacts(sim_res, tmp_path / "artifacts")
    assert (out_dir / "trades.csv").is_file()
    assert (out_dir / "equity_curve.parquet").is_file()
    assert (out_dir / "metrics.json").is_file()
    assert (out_dir / "summary.md").is_file()
    loaded_json = json.loads((out_dir / "metrics.json").read_text(encoding="utf-8"))
    assert loaded_json["config_hash"] == sim_res.config_hash

    split_ts = _T0 + timedelta(hours=4 * 700)
    split_res = run_is_oos_split(cfg, data_map, split_ts=split_ts)
    assert split_res.in_sample.metrics.end_ts <= split_ts
    assert split_res.out_of_sample.metrics.start_ts > split_ts

    wf_windows = run_walk_forward(cfg, data_map, window_days=60, step_days=45)
    assert len(wf_windows) >= 2

    sens = run_parameter_sensitivity(cfg, data_map)
    assert len(sens.points) == 27
    assert 0.0 <= sens.profitable_fraction <= 1.0

    # End-to-end CLI test with ParquetCandleStore in tmp_path
    raw_dir = tmp_path / "raw"
    curated_dir = tmp_path / "curated"
    store = ParquetCandleStore(raw_dir=raw_dir, curated_dir=curated_dir, exchange="bybit")
    store.save_curated(_BTC, Timeframe.H4, btc_df)
    store.save_curated(_ETH, Timeframe.H4, eth_df)

    cfg_file = tmp_path / "bt.toml"
    cfg_file.write_text(
        "\n".join(
            [
                'mode = "backtest"',
                "[storage]",
                f'raw_data_dir = "{raw_dir.as_posix()}"',
                f'curated_data_dir = "{curated_dir.as_posix()}"',
                f'runs_dir = "{(tmp_path / "runs").as_posix()}"',
                f'db_path = "{(tmp_path / "runs" / "bt.sqlite").as_posix()}"',
                f'log_file = "{(tmp_path / "logs" / "bt.jsonl").as_posix()}"',
                f'lock_file = "{(tmp_path / "runs" / "bt.lock").as_posix()}"',
                "[observability]",
                "log_json = false",
            ]
        ),
        encoding="utf-8",
    )
    cli_out = tmp_path / "cli_out"
    try:
        res = CliRunner().invoke(
            app,
            [
                "backtest",
                "--config",
                str(cfg_file),
                "--out",
                str(cli_out),
                "--validate",
                "--split-date",
                "2023-05-01",
            ],
        )
    finally:
        root = logging.getLogger()
        for handler in list(root.handlers):
            handler.close()
            root.removeHandler(handler)
    assert res.exit_code == 0, res.output
    assert "Backtest complete" in res.output
    assert "Validation complete" in res.output
    assert (cli_out / "summary.md").is_file()
    assert (cli_out / "validation.md").is_file()
    assert (cli_out / "validation.json").is_file()
