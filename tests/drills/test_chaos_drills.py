from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import ccxt

from bot.adapters.ccxt_market_data import CcxtMarketDataAdapter
from bot.alerts import AlertSeverity, RecordingNotifier
from bot.config import BotConfig
from bot.data import OrderBookSnapshot, TickerSnapshot
from bot.domain import (
    Candle,
    Fill,
    MarketRules,
    Order,
    OrderStatus,
    OrderType,
    PortfolioState,
    Side,
    Symbol,
    Timeframe,
    TimeInForce,
)
from bot.execution import (
    FLAG_KILL_SWITCH_ACTIVE,
    FLAG_RECONCILIATION_HALTED,
    AccountBalance,
    ExchangeOrderResult,
    ExchangeTimeoutError,
    ExchangeTransientError,
)
from bot.runtime import TradingDaemon
from bot.storage import SqliteStateRepository

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")
_RULES = MarketRules(_BTC, Decimal("0.0001"), Decimal("0.1"), Decimal("0.0001"), Decimal("10"))


def _make_config(tmp_path: Path) -> BotConfig:
    base = BotConfig(mode="live")
    return base.model_copy(
        update={
            "exchange": base.exchange.model_copy(update={"universe": ("BTC/USDT",)}),
            "execution": base.execution.model_copy(
                update={"order_ttl_seconds": 4, "order_poll_interval_seconds": 2}
            ),
            "storage": base.storage.model_copy(
                update={
                    "raw_data_dir": tmp_path / "raw",
                    "curated_data_dir": tmp_path / "curated",
                    "runs_dir": tmp_path / "runs",
                    "db_path": tmp_path / "runs" / "drill.sqlite",
                    "log_file": tmp_path / "logs" / "drill.jsonl",
                    "lock_file": tmp_path / "runs" / "drill.lock",
                }
            ),
        }
    )


def _trend_candles(
    count: int = 260,
    *,
    breakout_last: bool = False,
    drop_idx: int | None = None,
    crash_price: float | None = None,
    omit_index: int | None = None,
) -> list[Candle]:
    candles: list[Candle] = []
    for i in range(count):
        if omit_index is not None and i == omit_index:
            continue
        px = 100.0 + (0.2 * i)
        if breakout_last and i == count - 1:
            px += 15.0
        if drop_idx is not None and i >= drop_idx and crash_price is not None:
            px = crash_price
        o = max(1.0, px - 0.1)
        c = max(1.0, px)
        h = max(o, c) + 0.5
        low_px = max(0.5, min(o, c) - 0.5)
        candles.append(
            Candle(
                symbol=_BTC,
                timeframe=Timeframe.H4,
                timestamp=_T0 + timedelta(hours=4 * i),
                open=Decimal(f"{o:.4f}"),
                high=Decimal(f"{h:.4f}"),
                low=Decimal(f"{low_px:.4f}"),
                close=Decimal(f"{c:.4f}"),
                volume=Decimal("100"),
            )
        )
    return candles


class _ChaosExchange:
    def __init__(
        self,
        candles: list[Candle],
        *,
        initial_usdt: Decimal = Decimal("10000"),
    ) -> None:
        self.candles = candles
        self.balances: dict[str, Decimal] = {"USDT": initial_usdt, "BTC": Decimal("0")}
        self.orders: dict[str, ExchangeOrderResult] = {}
        self.fills: dict[str, list[Fill]] = {}
        self.create_calls = 0
        self.timeout_after_accept = False
        self.partial_fill_mode = False
        self.raise_503_on_ohlcv = False
        self.current_price = candles[-1].close

    def load_markets(self, *, force_refresh: bool = False) -> dict[Symbol, MarketRules]:
        _ = force_refresh
        return {_BTC: _RULES}

    def fetch_ohlcv(
        self,
        symbol: Symbol,
        timeframe: Timeframe,
        *,
        since_ms: int | None = None,
        limit: int | None = None,
    ) -> list[Candle]:
        _ = (symbol, timeframe)
        if self.raise_503_on_ohlcv:
            raise ExchangeTransientError("503 service unavailable (maintenance)")
        rows = [
            c
            for c in self.candles
            if since_ms is None or int(c.timestamp.timestamp() * 1000) >= since_ms
        ]
        return rows[:limit] if limit is not None else rows

    def fetch_order_book(self, symbol: Symbol, *, limit: int = 5) -> OrderBookSnapshot:
        _ = (symbol, limit)
        bid = self.current_price
        ask = self.current_price + Decimal("0.1")
        return OrderBookSnapshot(_BTC, bid, ask, self.candles[-1].timestamp)

    def fetch_ticker(self, symbol: Symbol) -> TickerSnapshot:
        _ = symbol
        return TickerSnapshot(
            _BTC,
            self.current_price,
            self.current_price,
            self.current_price + Decimal("0.1"),
            self.candles[-1].timestamp,
        )

    def create_order(
        self,
        *,
        client_order_id: str,
        symbol: Symbol,
        side: Side,
        order_type: OrderType,
        time_in_force: TimeInForce,
        qty: Decimal,
        price: Decimal | None = None,
        stop_price: Decimal | None = None,
    ) -> ExchangeOrderResult:
        _ = (order_type, time_in_force, price, stop_price)
        self.create_calls += 1
        exec_px = self.current_price + Decimal("0.1") if side is Side.BUY else self.current_price
        ex_id = f"ex-{self.create_calls}"

        fill_qty = qty
        status = OrderStatus.FILLED
        if self.partial_fill_mode and side is Side.BUY:
            fill_qty = qty - Decimal("0.0001")
            status = OrderStatus.PARTIALLY_FILLED

        fill = Fill(
            fill_id=f"fill-{self.create_calls}",
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            qty=fill_qty,
            price=exec_px,
            fee_amount=Decimal("0"),
            fee_asset=symbol.base if side is Side.BUY else symbol.quote,
            timestamp=self.candles[-1].timestamp + timedelta(seconds=1),
        )
        if side is Side.BUY:
            self.balances["USDT"] -= fill_qty * exec_px
            self.balances["BTC"] += fill_qty
        else:
            self.balances["BTC"] -= fill_qty
            self.balances["USDT"] += fill_qty * exec_px

        res = ExchangeOrderResult(
            exchange_order_id=ex_id,
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            status=status,
            filled_qty=fill_qty,
            avg_fill_price=exec_px,
            fills=(fill,),
        )
        self.orders[client_order_id] = res
        self.fills[client_order_id] = [fill]
        if self.timeout_after_accept:
            raise ExchangeTimeoutError("socket drop after accept")
        return res

    def fetch_order_by_client_id(
        self,
        client_order_id: str,
        symbol: Symbol,
    ) -> ExchangeOrderResult | None:
        _ = symbol
        return self.orders.get(client_order_id)

    def fetch_open_orders(self, symbol: Symbol | None = None) -> list[ExchangeOrderResult]:
        return [
            o
            for o in self.orders.values()
            if not o.status.is_terminal and (symbol is None or o.symbol == symbol)
        ]

    def cancel_order(
        self,
        *,
        exchange_order_id: str | None,
        client_order_id: str,
        symbol: Symbol,
    ) -> ExchangeOrderResult:
        _ = (exchange_order_id, symbol)
        prev = self.orders[client_order_id]
        canceled = ExchangeOrderResult(
            exchange_order_id=prev.exchange_order_id,
            client_order_id=prev.client_order_id,
            symbol=prev.symbol,
            side=prev.side,
            status=OrderStatus.CANCELED,
            filled_qty=prev.filled_qty,
            avg_fill_price=prev.avg_fill_price,
            fills=prev.fills,
        )
        self.orders[client_order_id] = canceled
        return canceled

    def fetch_balance(self) -> AccountBalance:
        return AccountBalance(
            free=dict(self.balances),
            used={k: Decimal("0") for k in self.balances},
            total=dict(self.balances),
        )

    def fetch_fills_for_order(
        self,
        *,
        exchange_order_id: str | None,
        client_order_id: str,
        symbol: Symbol,
    ) -> list[Fill]:
        _ = (exchange_order_id, symbol)
        return list(self.fills.get(client_order_id, []))


def test_drill_1_timeout_on_create_order_recovers_without_double_buy(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    candles = _trend_candles(count=260, breakout_last=True)
    bar_ts = candles[-1].timestamp
    now_ts = bar_ts + timedelta(hours=4, seconds=10)

    ex = _ChaosExchange(candles)
    ex.timeout_after_accept = True
    notifier = RecordingNotifier()
    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        daemon = TradingDaemon(
            config=cfg,
            exchange=ex,
            repo=repo,
            notifier=notifier,
            sleep_fn=lambda _: None,
            now_fn=lambda: now_ts,
        )
        daemon.startup()
        summary_1 = daemon.process_bar(bar_ts, now_utc=now_ts)
        assert summary_1.orders_executed == 1
        assert ex.create_calls == 1
        assert _BTC in daemon.portfolio.positions

        # Re-evaluating the same bar never double-buys
        summary_2 = daemon.process_bar(bar_ts, now_utc=now_ts)
        assert summary_2.orders_executed == 0
        assert ex.create_calls == 1
        daemon.shutdown()
    finally:
        repo.close()


def test_drill_2_partial_fill_leaving_dust_does_not_loop(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    candles = _trend_candles(count=260, breakout_last=True)
    bar_ts = candles[-1].timestamp
    now_ts = bar_ts + timedelta(hours=4, seconds=10)

    ex = _ChaosExchange(candles)
    notifier = RecordingNotifier()
    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        # Pre-seed an open position whose exit leaves 0.0001 BTC dust (< min_cost 10 USDT at px=100)
        pf = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0).apply_fill(
            Fill(
                "b0",
                "c0",
                _BTC,
                Side.BUY,
                Decimal("1.0000"),
                Decimal("100"),
                Decimal("0"),
                "BTC",
                _T0,
            ),
            _RULES,
            initial_stop_price=Decimal("90"),
        )
        # Crash price to 80 triggers TRAILING_STOP exit; partial sell of 0.9999 leaves 0.0001 dust
        crash_candles = _trend_candles(count=260, drop_idx=259, crash_price=80.0)
        ex.candles = crash_candles
        ex.current_price = Decimal("80")
        ex.balances = {"USDT": pf.cash_usdt, "BTC": Decimal("1.0000")}
        ex.partial_fill_mode = False

        # Sell of 0.9999 leaves 0.0001 BTC dust (<10 USDT min_cost)
        pf_dust = pf.apply_fill(
            Fill(
                "s0",
                "c1",
                _BTC,
                Side.SELL,
                Decimal("0.9999"),
                Decimal("80"),
                Decimal("0"),
                "USDT",
                bar_ts,
            ),
            _RULES,
        )
        assert _BTC not in pf_dust.positions
        assert pf_dust.dust[_BTC].qty == Decimal("0.0001")
        ex.balances = {"USDT": pf_dust.cash_usdt, "BTC": Decimal("0.0001")}

        repo.save_portfolio_state(pf_dust, mark_prices={}, as_of_utc=bar_ts)
        daemon = TradingDaemon(
            config=cfg,
            exchange=ex,
            repo=repo,
            notifier=notifier,
            sleep_fn=lambda _: None,
            now_fn=lambda: now_ts,
        )
        daemon.startup()
        # Running bar cycle must NOT attempt to sell un-tradable dust
        res = daemon.process_bar(crash_candles[-1].timestamp, now_utc=now_ts)
        assert res.orders_executed == 0
        assert ex.create_calls == 0
        daemon.shutdown()
    finally:
        repo.close()


def test_drill_3_exchange_429_backoff_and_503_maintenance_skip(tmp_path: Path) -> None:
    # Part A: CcxtMarketDataAdapter 429 retry/backoff succeeds on second attempt
    class _RateLimitedClient:
        precisionMode = getattr(ccxt, "TICK_SIZE", 4)

        def __init__(self) -> None:
            self.calls = 0

        def load_markets(self, reload: bool = False) -> dict[str, object]:
            _ = reload
            return {}

        def fetch_ohlcv(
            self,
            symbol: str,
            timeframe: str = "4h",
            since: int | None = None,
            limit: int | None = None,
        ) -> list[list[float | int]]:
            _ = (symbol, timeframe, since, limit)
            self.calls += 1
            if self.calls == 1:
                raise ccxt.RateLimitExceeded("429 simulated")
            return [[int(_T0.timestamp() * 1000), 100, 101, 99, 100, 10]]

        def fetch_order_book(self, symbol: str, limit: int | None = None) -> dict[str, object]:
            _ = (symbol, limit)
            return {}

        def fetch_ticker(self, symbol: str) -> dict[str, object]:
            _ = symbol
            return {}

    sleeps: list[float] = []
    adapter = CcxtMarketDataAdapter(
        client=_RateLimitedClient(),
        sleep_fn=sleeps.append,
        jitter_fn=lambda a, b: 0.0,
    )
    assert len(adapter.fetch_ohlcv(_BTC, Timeframe.H4)) == 1
    assert sleeps == [1.0]

    # Part B: Persistent 503 on OHLCV in daemon skips entries cleanly and emits WARNING alert
    cfg = _make_config(tmp_path)
    candles = _trend_candles(count=260, breakout_last=True)
    bar_ts = candles[-1].timestamp
    now_ts = bar_ts + timedelta(hours=4, seconds=10)
    ex = _ChaosExchange(candles)
    ex.raise_503_on_ohlcv = True
    notifier = RecordingNotifier()
    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        daemon = TradingDaemon(
            config=cfg,
            exchange=ex,
            repo=repo,
            notifier=notifier,
            sleep_fn=lambda _: None,
            now_fn=lambda: now_ts,
        )
        daemon.startup()
        summary = daemon.process_bar(bar_ts, now_utc=now_ts)
        assert summary.skipped_data_gap_symbols == (_BTC,)
        assert summary.orders_executed == 0
        assert any(a.severity is AlertSeverity.WARNING for a in notifier.alerts)
        daemon.shutdown()
    finally:
        repo.close()


def test_drill_4_crash_after_created_db_write_recovers_safely(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    candles = _trend_candles(count=260, breakout_last=True)
    bar_ts = candles[-1].timestamp
    now_ts = bar_ts + timedelta(hours=4, seconds=10)
    ex = _ChaosExchange(candles)
    notifier = RecordingNotifier()
    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        # Simulate crash immediately after CREATED order row persisted before API submission
        crashed_order = Order(
            client_order_id="tb-lv-BTCUSDT-1770000000-b-01",
            symbol=_BTC,
            side=Side.BUY,
            order_type=OrderType.LIMIT,
            time_in_force=TimeInForce.GTC,
            qty=Decimal("0.5000"),
            limit_price=Decimal("160.0"),
            bar_ts=bar_ts,
            created_at=now_ts,
            updated_at=now_ts,
            status=OrderStatus.CREATED,
        )
        repo.upsert_order(crashed_order)

        daemon = TradingDaemon(
            config=cfg,
            exchange=ex,
            repo=repo,
            notifier=notifier,
            sleep_fn=lambda _: None,
            now_fn=lambda: now_ts,
        )
        daemon.startup()
        # Startup reconcile flags missing exchange order, halts entries, and alerts CRITICAL
        assert repo.get_bool_flag(FLAG_RECONCILIATION_HALTED) is True
        assert any(a.severity is AlertSeverity.CRITICAL for a in notifier.alerts)
        summary = daemon.process_bar(bar_ts, now_utc=now_ts)
        assert summary.halted is True
        assert summary.orders_executed == 0
        daemon.shutdown()
    finally:
        repo.close()


def test_drill_5_missing_ohlcv_candle_gap_skips_entries_and_alerts(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    # Omit bar 250 inside the lookback window -> DATA_GAP detected
    candles = _trend_candles(count=260, breakout_last=True, omit_index=250)
    bar_ts = candles[-1].timestamp
    now_ts = bar_ts + timedelta(hours=4, seconds=10)
    ex = _ChaosExchange(candles)
    notifier = RecordingNotifier()
    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        daemon = TradingDaemon(
            config=cfg,
            exchange=ex,
            repo=repo,
            notifier=notifier,
            sleep_fn=lambda _: None,
            now_fn=lambda: now_ts,
        )
        daemon.startup()
        summary = daemon.process_bar(bar_ts, now_utc=now_ts)
        assert _BTC in summary.skipped_data_gap_symbols
        assert summary.orders_executed == 0
        assert ex.create_calls == 0
        warnings_after_first = [a for a in notifier.alerts if a.severity is AlertSeverity.WARNING]
        assert len(warnings_after_first) == 1

        # Re-running the same gapped bar must NOT spam duplicate WARNING alerts
        daemon.process_bar(bar_ts, now_utc=now_ts + timedelta(minutes=1))
        warnings_after_second = [a for a in notifier.alerts if a.severity is AlertSeverity.WARNING]
        assert len(warnings_after_second) == 1
        assert daemon._has_unprocessed_symbol(bar_ts) is False
        daemon.shutdown()
    finally:
        repo.close()


def test_drill_6_drawdown_kill_switch_flattens_and_persists_across_restart(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    # Seed open BTC position worth 5000 USDT + 5000 cash (HWM = 10000), then price crashes to 60
    # Equity = 5000 + (50 * 60) = 8000 => -20% drawdown >= -15% kill-switch!
    candles = _trend_candles(count=260, drop_idx=259, crash_price=60.0)
    bar_ts = candles[-1].timestamp
    now_ts = bar_ts + timedelta(hours=4, seconds=10)

    ex = _ChaosExchange(candles, initial_usdt=Decimal("5000"))
    ex.balances["BTC"] = Decimal("50.0000")
    ex.current_price = Decimal("60")

    pf = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0).apply_fill(
        Fill(
            "b0", "c0", _BTC, Side.BUY, Decimal("50.0000"), Decimal("100"), Decimal("0"), "BTC", _T0
        ),
        _RULES,
        initial_stop_price=Decimal("50"),  # below 60 so kill-switch fires rather than signal stop
    )
    notifier = RecordingNotifier()
    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        repo.save_portfolio_state(pf, mark_prices={_BTC: Decimal("100")}, as_of_utc=_T0)

        daemon = TradingDaemon(
            config=cfg,
            exchange=ex,
            repo=repo,
            notifier=notifier,
            sleep_fn=lambda _: None,
            now_fn=lambda: now_ts,
        )
        daemon.startup()
        summary = daemon.process_bar(bar_ts, now_utc=now_ts)
        assert summary.kill_switch_triggered is True
        assert summary.halted is True
        assert summary.orders_executed == 1
        assert _BTC not in daemon.portfolio.positions
        assert repo.get_bool_flag(FLAG_KILL_SWITCH_ACTIVE) is True
        assert any(a.severity is AlertSeverity.CRITICAL for a in notifier.alerts)
        daemon.shutdown()

        # Restart a brand-new daemon on a bullish breakout -> must stay halted!
        candles_rebound = _trend_candles(count=261, breakout_last=True)
        ex.candles = candles_rebound
        ex.current_price = candles_rebound[-1].close
        notifier2 = RecordingNotifier()
        daemon2 = TradingDaemon(
            config=cfg,
            exchange=ex,
            repo=repo,
            notifier=notifier2,
            sleep_fn=lambda _: None,
            now_fn=lambda: candles_rebound[-1].timestamp + timedelta(hours=4, seconds=10),
        )
        daemon2.startup()
        rebound_summary = daemon2.process_bar(
            candles_rebound[-1].timestamp,
            now_utc=candles_rebound[-1].timestamp + timedelta(hours=4, seconds=10),
        )
        assert rebound_summary.halted is True
        assert rebound_summary.orders_executed == 0
        daemon2.shutdown()
    finally:
        repo.close()


def test_daemon_run_loop_and_intrabar_emergency_stop(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    candles = _trend_candles(count=260, breakout_last=True)
    bar_ts = candles[-1].timestamp
    now_ts = bar_ts + timedelta(hours=4, seconds=10)

    ex = _ChaosExchange(candles)
    notifier = RecordingNotifier()
    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        daemon = TradingDaemon(
            config=cfg,
            exchange=ex,
            repo=repo,
            notifier=notifier,
            sleep_fn=lambda _: None,
            now_fn=lambda: now_ts,
        )
        daemon.run(max_cycles=1)
        assert _BTC in daemon.portfolio.positions
        assert notifier.heartbeat_pings >= 1

        # Re-open on same DB and trigger intrabar emergency flash crash (>1.5x stop distance)
        pos = daemon.portfolio.positions[_BTC]
        ex.current_price = Decimal("10")
        daemon2 = TradingDaemon(
            config=cfg,
            exchange=ex,
            repo=repo,
            notifier=notifier,
            sleep_fn=lambda _: None,
            now_fn=lambda: now_ts + timedelta(minutes=10),
        )
        daemon2.startup()
        assert pos.stop_price > Decimal("10")
        emerg = daemon2.check_intrabar_emergency(now_utc=now_ts + timedelta(minutes=10))
        assert len(emerg) == 1
        assert _BTC not in daemon2.portfolio.positions
        assert any(a.severity is AlertSeverity.CRITICAL for a in notifier.alerts)
        daemon2.shutdown()
    finally:
        repo.close()
