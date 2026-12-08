"""Integration tests for Shadow-vs-Backtest parity audit and CLI command."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from bot.adapters.shadow_exchange import ShadowExchangePort
from bot.backtest import default_bybit_spot_rules
from bot.cli import app
from bot.config import BotConfig
from bot.data import OrderBookSnapshot, ParquetCandleStore, TickerSnapshot, candles_to_dataframe
from bot.domain import Candle, MarketRules, Symbol, Timeframe
from bot.runtime import TradingDaemon, audit_shadow_parity, write_parity_artifacts
from bot.storage import SqliteStateRepository

runner = CliRunner()


class _ReplayMarketData:
    """In-memory MarketDataPort whose ticker/book track the active simulation bar."""

    def __init__(
        self,
        candles_by_symbol: dict[Symbol, list[Candle]],
        *,
        half_spread_bps: Decimal = Decimal("1"),
    ) -> None:
        self._candles = candles_by_symbol
        self._half_spread_rate = half_spread_bps / Decimal("10000")
        self.current_ts: datetime = candles_by_symbol[Symbol.parse("BTC/USDT")][-1].timestamp
        self._rules = {sym: default_bybit_spot_rules(sym) for sym in candles_by_symbol}

    def fetch_ohlcv(
        self,
        symbol: Symbol,
        timeframe: Timeframe,
        *,
        since_ms: int | None = None,
        limit: int | None = None,
    ) -> list[Candle]:
        rows = [c for c in self._candles[symbol] if c.timestamp <= self.current_ts]
        if since_ms is not None:
            since_dt = datetime.fromtimestamp(since_ms / 1000, tz=UTC)
            rows = [c for c in rows if c.timestamp >= since_dt]
        if limit is not None:
            rows = rows[:limit]
        return rows

    def fetch_ticker(self, symbol: Symbol) -> TickerSnapshot:
        latest = [c for c in self._candles[symbol] if c.timestamp <= self.current_ts][-1]
        close = latest.close
        bid = close * (Decimal("1") - self._half_spread_rate)
        ask = close * (Decimal("1") + self._half_spread_rate)
        return TickerSnapshot(
            symbol=symbol,
            bid=bid,
            ask=ask,
            last=close,
            timestamp=latest.timestamp,
        )

    def fetch_order_book(self, symbol: Symbol, *, limit: int = 20) -> OrderBookSnapshot:
        latest = [c for c in self._candles[symbol] if c.timestamp <= self.current_ts][-1]
        close = latest.close
        bid = close * (Decimal("1") - self._half_spread_rate)
        ask = close * (Decimal("1") + self._half_spread_rate)
        return OrderBookSnapshot(
            symbol=symbol,
            best_bid=bid,
            best_ask=ask,
            timestamp=latest.timestamp,
        )

    def load_markets(self, *, force_refresh: bool = False) -> dict[Symbol, MarketRules]:
        return dict(self._rules)


def _make_candles_with_roundtrip(
    *,
    start_ts: datetime,
    include_second_open_entry: bool = False,
) -> tuple[dict[Symbol, list[Candle]], int]:
    """Create 4h OHLCV series producing deterministic Donchian entry/exit parity events."""
    tf = Timeframe.H4
    btc = Symbol.parse("BTC/USDT")
    eth = Symbol.parse("ETH/USDT")

    btc_closes: list[Decimal] = []
    # Bars 0..199: stable baseline ~100 with small oscillation so ATR14 > 0
    for i in range(200):
        btc_closes.append(Decimal("100") + Decimal(str((i % 3) - 1)) * Decimal("0.5"))
    # Bars 200..249 (50 bars): gentle uptrend from 101 -> 125 so ema_fast(50) > ema_slow(200)
    for i in range(50):
        btc_closes.append(Decimal("101") + Decimal(str(i)) * Decimal("0.5"))
    # Bars 250..255 (6 bars): sideways pause at 124 (below 20-bar Donchian high ~125.7)
    for _ in range(6):
        btc_closes.append(Decimal("124"))

    burn_in_start_idx = len(btc_closes)  # 256 (>= warmup_bars 250)

    # Hold 2 bars in burn-in before breakout #1 (BUY #1)
    btc_closes.extend([Decimal("124"), Decimal("124")])
    # Plateau for 12 bars rising slightly into 132 so 10-bar Donchian exit low climbs to ~130
    for px in (
        "130",
        "131",
        "131.5",
        "132",
        "132",
        "132",
        "132",
        "132",
        "132",
        "132",
        "132",
        "132",
    ):
        btc_closes.append(Decimal(px))
    # Gentle step-down below 10-bar Donchian low (~131.8) without touching trailing stop -> SELL #1
    for px in ("131", "130", "129", "129", "129"):
        btc_closes.append(Decimal(px))

    if include_second_open_entry:
        # Second breakout above recent 132.2 high -> still-open BUY #2 at w_end
        btc_closes.extend([Decimal("135"), Decimal("137"), Decimal("139")])

    btc_list: list[Candle] = []
    eth_list: list[Candle] = []
    for idx, close in enumerate(btc_closes):
        ts = start_ts + (tf.duration * idx)
        wick = Decimal("0.2")
        btc_list.append(
            Candle(
                symbol=btc,
                timeframe=tf,
                timestamp=ts,
                open=close,
                high=close + wick,
                low=close - wick,
                close=close,
                volume=Decimal("500"),
            )
        )
        eth_close = Decimal("50")
        eth_list.append(
            Candle(
                symbol=eth,
                timeframe=tf,
                timestamp=ts,
                open=eth_close,
                high=eth_close + Decimal("0.1"),
                low=eth_close - Decimal("0.1"),
                close=eth_close,
                volume=Decimal("500"),
            )
        )
    return {btc: btc_list, eth: eth_list}, burn_in_start_idx


def _make_parity_config(tmp_path: Path) -> BotConfig:
    cfg = BotConfig(mode="shadow")
    return cfg.model_copy(
        update={
            "execution": cfg.execution.model_copy(
                update={
                    "backtest_fee_bps": Decimal("10"),
                    "backtest_slippage_bps": Decimal("5"),
                    "enable_exchange_hard_stop": False,
                }
            ),
            "storage": cfg.storage.model_copy(
                update={
                    "db_path": tmp_path / "shadow.sqlite",
                    "log_file": tmp_path / "shadow.jsonl",
                    "lock_file": tmp_path / "shadow.lock",
                    "raw_data_dir": tmp_path / "data" / "raw",
                    "curated_data_dir": tmp_path / "data" / "curated",
                }
            ),
        }
    )


def _run_shadow_bars(
    cfg: BotConfig,
    repo: SqliteStateRepository,
    candles: dict[Symbol, list[Candle]],
    *,
    burn_in_start_idx: int,
    half_spread_bps: Decimal = Decimal("1"),
) -> None:
    btc = Symbol.parse("BTC/USDT")
    market_data = _ReplayMarketData(candles, half_spread_bps=half_spread_bps)
    shadow_ex = ShadowExchangePort(
        market_data=market_data,
        initial_cash_usdt=cfg.backtest.initial_equity_usdt,
        fee_bps=cfg.execution.backtest_fee_bps,
    )
    now_holder = [candles[btc][burn_in_start_idx].timestamp + timedelta(hours=4, seconds=5)]
    daemon = TradingDaemon(
        config=cfg,
        exchange=shadow_ex,
        repo=repo,
        now_fn=lambda: now_holder[0],
        run_id="shadow-parity-test",
    )
    daemon.startup()
    try:
        for bar in candles[btc][burn_in_start_idx:]:
            market_data.current_ts = bar.timestamp
            now_utc = bar.timestamp + timedelta(hours=4, seconds=5)
            now_holder[0] = now_utc
            daemon.process_bar(bar.timestamp, now_utc=now_utc)
    finally:
        daemon.shutdown()


def test_shadow_daemon_matches_backtest_100_percent_and_cli_passes(tmp_path: Path) -> None:
    start_ts = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    candles, burn_in_idx = _make_candles_with_roundtrip(
        start_ts=start_ts,
        include_second_open_entry=True,
    )
    cfg = _make_parity_config(tmp_path)
    cfg_file = tmp_path / "parity.toml"
    cfg_file.write_text(
        "\n".join(
            [
                'mode = "shadow"',
                "[execution]",
                'backtest_fee_bps = "10"',
                'backtest_slippage_bps = "5"',
                "enable_exchange_hard_stop = false",
                "[storage]",
                f'db_path = "{(tmp_path / "shadow.sqlite").as_posix()}"',
                f'log_file = "{(tmp_path / "shadow.jsonl").as_posix()}"',
                f'lock_file = "{(tmp_path / "shadow.lock").as_posix()}"',
                f'raw_data_dir = "{(tmp_path / "data" / "raw").as_posix()}"',
                f'curated_data_dir = "{(tmp_path / "data" / "curated").as_posix()}"',
            ]
        ),
        encoding="utf-8",
    )

    store = ParquetCandleStore(
        raw_dir=cfg.storage.raw_data_dir,
        curated_dir=cfg.storage.curated_data_dir,
        exchange="binance",
    )
    frames: dict[Symbol, pd.DataFrame] = {}
    for sym, clist in candles.items():
        df = candles_to_dataframe(clist)
        frames[sym] = df
        store.save_curated(sym, Timeframe.H4, df)

    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        _run_shadow_bars(cfg, repo, candles, burn_in_start_idx=burn_in_idx)
        report = audit_shadow_parity(config=cfg, repo=repo, candles_by_symbol=frames)
    finally:
        repo.close()

    assert report.passed is True
    assert report.signal_parity_pct == 1.0
    assert report.shadow_event_count == 3  # BUY #1, SELL #1, still-open BUY #2
    assert report.backtest_event_count == 3
    assert report.missing_in_shadow == ()
    assert report.extra_in_shadow == ()
    assert report.slippage_within_budget is True
    assert report.avg_slippage_bps <= Decimal("2")

    out_dir = tmp_path / "parity_out"
    res = runner.invoke(
        app,
        [
            "parity-check",
            "--config",
            str(cfg_file),
            "--source",
            "binance",
            "--out",
            str(out_dir),
        ],
    )
    assert res.exit_code == 0, res.output
    assert "PASS" in res.output
    payload = json.loads((out_dir / "parity.json").read_text(encoding="utf-8"))
    assert payload["passed"] is True
    assert payload["shadow_event_count"] == 3
    assert (out_dir / "parity.md").is_file()


def test_parity_audit_flags_slippage_budget_divergence_and_reconcile_halt(tmp_path: Path) -> None:
    start_ts = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    candles, burn_in_idx = _make_candles_with_roundtrip(
        start_ts=start_ts,
        include_second_open_entry=False,
    )
    cfg = _make_parity_config(tmp_path)
    frames = {sym: candles_to_dataframe(clist) for sym, clist in candles.items()}

    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        # Half-spread 12 bps (24 bps spread < 30 bps guard, > 2 * 5 bps slippage budget)
        _run_shadow_bars(
            cfg,
            repo,
            candles,
            burn_in_start_idx=burn_in_idx,
            half_spread_bps=Decimal("12"),
        )
        repo.set_flag("reconciliation_halted", "true")

        report = audit_shadow_parity(config=cfg, repo=repo, candles_by_symbol=frames)
        assert report.passed is False
        assert report.shadow_event_count == 2  # BUY #1 and SELL #1
        assert report.slippage_within_budget is False
        assert report.reconciliation_halted is True
        assert any("avg_slippage_bps" in f for f in report.failures)
        assert "reconciliation_halted=true" in report.failures

        out_fail = write_parity_artifacts(report, tmp_path / "fail_out")
        assert "FAIL" in (out_fail / "parity.md").read_text(encoding="utf-8")
    finally:
        repo.close()


def test_parity_audit_requires_non_empty_db(tmp_path: Path) -> None:
    cfg = _make_parity_config(tmp_path)
    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        with pytest.raises(ValueError, match="no equity snapshots or orders"):
            audit_shadow_parity(config=cfg, repo=repo, candles_by_symbol={})
    finally:
        repo.close()
