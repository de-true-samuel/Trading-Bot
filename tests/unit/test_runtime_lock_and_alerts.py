from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from bot.adapters.shadow_exchange import ShadowExchangePort
from bot.alerts import AlertSeverity, HttpNotifier
from bot.config import RuntimeSecrets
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
from bot.execution import reconcile_state
from bot.runtime import (
    InstanceAlreadyRunningError,
    InstanceLock,
    export_ledger_csv,
    latest_expected_closed_bar_open,
    next_bar_wakeup_utc,
)
from bot.storage import SqliteStateRepository

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")
_RULES = MarketRules(_BTC, Decimal("0.0001"), Decimal("0.1"), Decimal("0.0001"), Decimal("10"))


def test_instance_lock_prevents_concurrent_process(tmp_path: Path) -> None:
    lock_file = tmp_path / "bot.lock"
    lock_a = InstanceLock(lock_file)
    lock_b = InstanceLock(lock_file)

    lock_a.acquire()
    try:
        with pytest.raises(InstanceAlreadyRunningError):
            lock_b.acquire()
    finally:
        lock_a.release()

    assert lock_file.read_text(encoding="utf-8").strip().isdigit()
    with lock_b:
        assert lock_file.is_file()


def test_http_notifier_sends_and_swallows_network_errors() -> None:
    calls: list[tuple[str, str]] = []
    fail_mode = False

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if fail_mode:
            return httpx.Response(500, json={"ok": False})
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    secrets = RuntimeSecrets(
        telegram_bot_token=SecretStr("tg-tok"),
        telegram_chat_id="12345",
        discord_webhook_url=SecretStr("https://discord.example/hook"),
        heartbeat_ping_url=SecretStr("https://hc.example/ping"),
    )
    notifier = HttpNotifier(secrets, client=client)
    notifier.notify(AlertSeverity.CRITICAL, "Test", "hello", context={"symbol": "BTC/USDT"})
    notifier.ping_heartbeat()
    assert len(calls) == 3

    fail_mode = True
    # Must never raise even on HTTP 500
    notifier.notify(AlertSeverity.WARNING, "Fail", "ignored")
    notifier.ping_heartbeat()


def test_bar_clock_helpers() -> None:
    # 04:00:04Z -> 00:00Z bar NOT ready (+5s grace), so latest closed is prior 20:00Z
    t_before = datetime(2026, 1, 2, 4, 0, 4, tzinfo=UTC)
    assert latest_expected_closed_bar_open(t_before, Timeframe.H4) == datetime(
        2026, 1, 1, 20, 0, tzinfo=UTC
    )
    assert next_bar_wakeup_utc(t_before, Timeframe.H4) == datetime(2026, 1, 2, 4, 0, 5, tzinfo=UTC)

    t_after = datetime(2026, 1, 2, 4, 0, 5, tzinfo=UTC)
    assert latest_expected_closed_bar_open(t_after, Timeframe.H4) == datetime(
        2026, 1, 2, 0, 0, tzinfo=UTC
    )
    assert next_bar_wakeup_utc(t_after, Timeframe.H4) == datetime(2026, 1, 2, 8, 0, 5, tzinfo=UTC)


class _FakeMarketData:
    def __init__(self, *, raise_load_markets: bool = False) -> None:
        self.book = OrderBookSnapshot(_BTC, Decimal("49990"), Decimal("50000"), _T0)
        self.ticker_price = Decimal("50000")
        self.raise_load_markets = raise_load_markets

    def load_markets(self, *, force_refresh: bool = False) -> dict[Symbol, MarketRules]:
        _ = force_refresh
        if self.raise_load_markets:
            raise NotImplementedError("binance vision historical-only")
        return {_BTC: _RULES}

    def fetch_ohlcv(
        self,
        symbol: Symbol,
        timeframe: Timeframe,
        *,
        since_ms: int | None = None,
        limit: int | None = None,
    ) -> list[Candle]:
        _ = (symbol, timeframe, since_ms, limit)
        return []

    def fetch_order_book(self, symbol: Symbol, *, limit: int = 5) -> OrderBookSnapshot:
        _ = (symbol, limit)
        return self.book

    def fetch_ticker(self, symbol: Symbol) -> TickerSnapshot:
        _ = symbol
        return TickerSnapshot(_BTC, self.ticker_price, Decimal("49990"), Decimal("50000"), _T0)


def test_shadow_exchange_and_ledger_export(tmp_path: Path) -> None:
    md = _FakeMarketData()
    shadow = ShadowExchangePort(market_data=md, initial_cash_usdt=Decimal("10000"))

    # Limit buy crossing best_ask fills immediately
    buy_res = shadow.create_order(
        client_order_id="sh-1",
        symbol=_BTC,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.GTC,
        qty=Decimal("0.1000"),
        price=Decimal("50050"),
    )
    assert buy_res.status is OrderStatus.FILLED
    bal = shadow.fetch_balance()
    assert bal.total["BTC"] == Decimal("0.0999")
    assert bal.total["USDT"] == Decimal("5000")

    # Passive limit buy below best_ask stays OPEN then cancels cleanly
    open_res = shadow.create_order(
        client_order_id="sh-2",
        symbol=_BTC,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.GTC,
        qty=Decimal("0.0200"),
        price=Decimal("49000"),
    )
    assert open_res.status is OrderStatus.OPEN
    assert len(shadow.fetch_open_orders(_BTC)) == 1
    cxl = shadow.cancel_order(
        exchange_order_id=open_res.exchange_order_id,
        client_order_id="sh-2",
        symbol=_BTC,
    )
    assert cxl.status is OrderStatus.CANCELED

    repo = SqliteStateRepository(tmp_path / "ledger.sqlite")
    try:
        ord_rec = Order(
            client_order_id="sh-1",
            symbol=_BTC,
            side=Side.BUY,
            order_type=OrderType.LIMIT,
            time_in_force=TimeInForce.GTC,
            qty=Decimal("0.1000"),
            limit_price=Decimal("50050"),
            bar_ts=_T0,
            created_at=_T0,
            updated_at=_T0,
            status=OrderStatus.FILLED,
            exchange_order_id="shadow-1",
            filled_qty=Decimal("0.1000"),
            avg_fill_price=Decimal("50000"),
        )
        repo.upsert_order(ord_rec)
        fill = buy_res.fills[0]
        assert isinstance(fill, Fill)
        repo.record_fill(fill)
        csv_path = tmp_path / "out" / "ledger.csv"
        exported = export_ledger_csv(repo, csv_path)
        assert exported == 1
        assert "sh-1" in csv_path.read_text(encoding="utf-8")
    finally:
        repo.close()


def test_shadow_rehydration_binance_fallback_and_stop_trigger(tmp_path: Path) -> None:
    md = _FakeMarketData(raise_load_markets=True)
    shadow = ShadowExchangePort(
        market_data=md,
        initial_cash_usdt=Decimal("10000"),
        market_rules={_BTC: _RULES},
    )
    assert shadow.load_markets() == {_BTC: _RULES}

    pf = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0).apply_fill(
        Fill(
            "b1",
            "c1",
            _BTC,
            Side.BUY,
            Decimal("0.1000"),
            Decimal("50000"),
            Decimal("0"),
            "BTC",
            _T0,
        ),
        _RULES,
        initial_stop_price=Decimal("47500"),
    )
    stop_ord = Order(
        client_order_id="sh-stop-1",
        symbol=_BTC,
        side=Side.SELL,
        order_type=OrderType.STOP_LIMIT,
        time_in_force=TimeInForce.GTC,
        qty=Decimal("0.1000"),
        limit_price=Decimal("44550"),
        stop_price=Decimal("45000"),
        bar_ts=_T0,
        created_at=_T0,
        updated_at=_T0,
        status=OrderStatus.OPEN,
        exchange_order_id="shadow-stop-1",
    )
    repo = SqliteStateRepository(tmp_path / "shadow_rehydrate.sqlite")
    try:
        repo.upsert_order(stop_ord)
        shadow.sync_from_state(pf, [stop_ord])
        rec = reconcile_state(
            exchange=shadow,
            repo=repo,
            portfolio=pf,
            rules_by_symbol={_BTC: _RULES},
            now_utc=_T0,
        )
        assert rec.clean is True

        # Trigger protective stop when ticker falls below 45000
        md.ticker_price = Decimal("44800")
        shadow.fetch_ticker(_BTC)
        triggered = shadow.fetch_order_by_client_id("sh-stop-1", _BTC)
        assert triggered is not None
        assert triggered.status is OrderStatus.FILLED
        assert triggered.filled_qty == Decimal("0.1000")
    finally:
        repo.close()
