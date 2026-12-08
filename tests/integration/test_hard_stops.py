from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from bot.adapters.shadow_exchange import ShadowExchangePort
from bot.alerts import RecordingNotifier
from bot.config import BotConfig
from bot.data import OrderBookSnapshot, TickerSnapshot
from bot.domain import Candle, MarketRules, OrderStatus, OrderType, Symbol, Timeframe
from bot.execution import compute_hard_stop_prices, reconcile_state
from bot.runtime import TradingDaemon
from bot.storage import SqliteStateRepository

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")
_RULES = MarketRules(_BTC, Decimal("0.0001"), Decimal("0.1"), Decimal("0.0001"), Decimal("10"))


class _LiveFeedStub:
    def __init__(self, candles: list[Candle]) -> None:
        self.candles = candles
        self.ticker_price = candles[-1].close

    def load_markets(self, *, force_refresh: bool = False) -> dict[Symbol, MarketRules]:
        _ = force_refresh
        raise NotImplementedError("binance historical only")

    def fetch_ohlcv(
        self,
        symbol: Symbol,
        timeframe: Timeframe,
        *,
        since_ms: int | None = None,
        limit: int | None = None,
    ) -> list[Candle]:
        _ = (symbol, timeframe)
        rows = [
            c
            for c in self.candles
            if since_ms is None or int(c.timestamp.timestamp() * 1000) >= since_ms
        ]
        return rows[:limit] if limit is not None else rows

    def fetch_order_book(self, symbol: Symbol, *, limit: int = 5) -> OrderBookSnapshot:
        _ = (symbol, limit)
        return OrderBookSnapshot(
            _BTC,
            self.ticker_price,
            self.ticker_price + Decimal("0.1"),
            self.candles[-1].timestamp,
        )

    def fetch_ticker(self, symbol: Symbol) -> TickerSnapshot:
        _ = symbol
        return TickerSnapshot(
            _BTC,
            self.ticker_price,
            self.ticker_price,
            self.ticker_price + Decimal("0.1"),
            self.candles[-1].timestamp,
        )


def _candles(count: int, *, breakout: bool = False, breakdown: bool = False) -> list[Candle]:
    out: list[Candle] = []
    for i in range(count):
        px = 100.0 + (0.2 * i)
        if breakout and i == count - 1:
            px += 15.0
        if breakdown and i == count - 1:
            px = 90.0
        o = px - 0.1
        c = px
        out.append(
            Candle(
                symbol=_BTC,
                timeframe=Timeframe.H4,
                timestamp=_T0 + timedelta(hours=4 * i),
                open=Decimal(f"{o:.4f}"),
                high=Decimal(f"{max(o, c) + 0.5:.4f}"),
                low=Decimal(f"{min(o, c) - 0.5:.4f}"),
                close=Decimal(f"{c:.4f}"),
                volume=Decimal("100"),
            )
        )
    return out


def test_compute_hard_stop_prices_quantization() -> None:
    trig, lim = compute_hard_stop_prices(
        entry_price=Decimal("50000"),
        initial_stop_price=Decimal("47500"),
        rules=_RULES,
        risk_mult=Decimal("2.0"),
        collar_pct=Decimal("0.01"),
    )
    assert trig == Decimal("45000.0")
    assert lim == Decimal("44550.0")


def test_daemon_places_and_cancels_exchange_hard_stop_on_exit(tmp_path: Path) -> None:
    base = BotConfig(mode="shadow")
    cfg = base.model_copy(
        update={
            "exchange": base.exchange.model_copy(update={"universe": ("BTC/USDT",)}),
            "execution": base.execution.model_copy(
                update={
                    "enable_exchange_hard_stop": True,
                    "order_ttl_seconds": 4,
                    "order_poll_interval_seconds": 2,
                }
            ),
            "storage": base.storage.model_copy(
                update={
                    "db_path": tmp_path / "runs" / "hs.sqlite",
                    "lock_file": tmp_path / "runs" / "hs.lock",
                }
            ),
        }
    )

    entry_candles = _candles(260, breakout=True)
    bar_entry = entry_candles[-1].timestamp
    now_entry = bar_entry + timedelta(hours=4, seconds=10)
    feed = _LiveFeedStub(entry_candles)
    shadow = ShadowExchangePort(
        market_data=feed,
        initial_cash_usdt=Decimal("10000"),
        market_rules={_BTC: _RULES},
    )
    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        daemon = TradingDaemon(
            config=cfg,
            exchange=shadow,
            repo=repo,
            notifier=RecordingNotifier(),
            sleep_fn=lambda _: None,
            now_fn=lambda: now_entry,
        )
        daemon.startup()
        daemon.process_bar(bar_entry, now_utc=now_entry)
        assert _BTC in daemon.portfolio.positions

        active_stops = [
            o for o in repo.list_active_orders() if o.order_type is OrderType.STOP_LIMIT
        ]
        assert len(active_stops) == 1
        assert active_stops[0].status is OrderStatus.OPEN
        assert active_stops[0].stop_price is not None

        # Reconcile stays clean while protective stop is open (base balance locked in used)
        rec = reconcile_state(
            exchange=shadow,
            repo=repo,
            portfolio=daemon.portfolio,
            rules_by_symbol={_BTC: _RULES},
            now_utc=now_entry + timedelta(minutes=5),
        )
        assert rec.clean is True

        # Next bar breaks down -> daemon cancels protective stop first, then sells full position
        exit_candles = _candles(261, breakdown=True)
        feed.candles = exit_candles
        feed.ticker_price = exit_candles[-1].close
        bar_exit = exit_candles[-1].timestamp
        now_exit = bar_exit + timedelta(hours=4, seconds=10)

        daemon.process_bar(bar_exit, now_utc=now_exit)
        assert _BTC not in daemon.portfolio.positions
        assert repo.list_active_orders() == []
        stop_after = repo.get_order(active_stops[0].client_order_id)
        assert stop_after is not None
        assert stop_after.status is OrderStatus.CANCELED
        daemon.shutdown()
    finally:
        repo.close()
