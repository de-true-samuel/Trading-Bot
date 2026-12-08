from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from bot.config import ExecutionConfig
from bot.data import OrderBookSnapshot, TickerSnapshot
from bot.domain import (
    Candle,
    Fill,
    MarketRules,
    OrderStatus,
    OrderType,
    PortfolioState,
    Side,
    Symbol,
    Timeframe,
    TimeInForce,
)
from bot.execution import (
    FLAG_CONSECUTIVE_REJECTIONS,
    FLAG_KILL_SWITCH_ACTIVE,
    FLAG_RECONCILIATION_HALTED,
    AccountBalance,
    ExchangeOrderResult,
    ExchangeRejectedError,
    ExchangeTimeoutError,
    ExecutionEngine,
    flatten_all,
    reconcile_state,
)
from bot.risk import OrderProposal
from bot.storage import SqliteStateRepository

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")
_RULES = MarketRules(_BTC, Decimal("0.0001"), Decimal("0.1"), Decimal("0.0001"), Decimal("10"))


class _FakeExchange:
    def __init__(self, initial_usdt: Decimal = Decimal("10000")) -> None:
        self.balances: dict[str, Decimal] = {"USDT": initial_usdt, "BTC": Decimal("0")}
        self.orders: dict[str, ExchangeOrderResult] = {}
        self.fills: dict[str, list[Fill]] = {}
        self.create_calls = 0
        self.mode: str = (
            "instant_fill"  # instant_fill | partial_then_open | reject | timeout_accepted
        )
        self.book = OrderBookSnapshot(_BTC, Decimal("49990"), Decimal("50000"), _T0)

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
        _ = (symbol, timeframe, since_ms, limit)
        return []

    def fetch_order_book(self, symbol: Symbol, *, limit: int = 5) -> OrderBookSnapshot:
        _ = (symbol, limit)
        return self.book

    def fetch_ticker(self, symbol: Symbol) -> TickerSnapshot:
        _ = symbol
        return TickerSnapshot(_BTC, Decimal("50000"), Decimal("49990"), Decimal("50000"), _T0)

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
        _ = (order_type, time_in_force, stop_price)
        self.create_calls += 1
        if self.mode == "reject":
            raise ExchangeRejectedError("insufficient balance")

        exec_px = price or Decimal("50000")
        ex_id = f"ex-{self.create_calls}"

        if self.mode == "partial_then_open":
            part_qty = qty / Decimal("2")
            fill = Fill(
                fill_id=f"f-{self.create_calls}-1",
                client_order_id=client_order_id,
                symbol=symbol,
                side=side,
                qty=part_qty,
                price=exec_px,
                fee_amount=part_qty * Decimal("0.001") if side is Side.BUY else Decimal("0"),
                fee_asset=symbol.base if side is Side.BUY else symbol.quote,
                timestamp=_T0 + timedelta(seconds=1),
            )
            self._apply_wallet(fill)
            res = ExchangeOrderResult(
                exchange_order_id=ex_id,
                client_order_id=client_order_id,
                symbol=symbol,
                side=side,
                status=OrderStatus.PARTIALLY_FILLED,
                filled_qty=part_qty,
                avg_fill_price=exec_px,
                fills=(fill,),
            )
            self.orders[client_order_id] = res
            self.fills[client_order_id] = [fill]
            return res

        # instant_fill OR timeout_accepted (exchange accepted & filled despite timeout!)
        fill_px = Decimal("50010") if side is Side.BUY else exec_px
        fee = qty * Decimal("0.001") if side is Side.BUY else qty * fill_px * Decimal("0.001")
        fill = Fill(
            fill_id=f"f-{self.create_calls}",
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            qty=qty,
            price=fill_px,
            fee_amount=fee,
            fee_asset=symbol.base if side is Side.BUY else symbol.quote,
            timestamp=_T0 + timedelta(seconds=1),
        )
        self._apply_wallet(fill)
        res = ExchangeOrderResult(
            exchange_order_id=ex_id,
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            status=OrderStatus.FILLED,
            filled_qty=qty,
            avg_fill_price=fill_px,
            fills=(fill,),
        )
        self.orders[client_order_id] = res
        self.fills[client_order_id] = [fill]
        if self.mode == "timeout_accepted":
            raise ExchangeTimeoutError("network dropped after exchange accepted")
        return res

    def _apply_wallet(self, fill: Fill) -> None:
        if fill.side is Side.BUY:
            self.balances["USDT"] -= fill.qty * fill.price
            net_btc = fill.qty - (fill.fee_amount if fill.fee_asset == "BTC" else Decimal("0"))
            self.balances["BTC"] += net_btc
        else:
            self.balances["BTC"] -= fill.qty
            net_usdt = (fill.qty * fill.price) - (
                fill.fee_amount if fill.fee_asset == "USDT" else Decimal("0")
            )
            self.balances["USDT"] += net_usdt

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


def test_oms_instant_fill_idempotency_and_reconcile_clean(tmp_path: Path) -> None:
    repo = SqliteStateRepository(tmp_path / "oms.sqlite")
    ex = _FakeExchange()
    try:
        engine = ExecutionEngine(
            exchange=ex,
            repo=repo,
            exec_config=ExecutionConfig(order_ttl_seconds=4, order_poll_interval_seconds=2),
            mode="shadow",
            sleep_fn=lambda _: None,
        )
        pf = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0)
        prop = OrderProposal(
            symbol=_BTC,
            side=Side.BUY,
            qty=Decimal("0.0400"),
            reference_price=Decimal("50000"),
            notional_usdt=Decimal("2000"),
            initial_stop_price=Decimal("47500"),
        )
        outcome = engine.execute_proposal(prop, _RULES, pf, bar_ts=_T0, now_utc=_T0, book=ex.book)
        assert outcome.submitted is True
        assert outcome.order.status is OrderStatus.FILLED
        assert outcome.portfolio.positions[_BTC].qty == Decimal("0.03996")
        assert outcome.implementation_shortfall_bps == Decimal("2.0")  # (50010-50000)/50000*10000

        # Idempotent second call does NOT hit create_order again
        dup = engine.execute_proposal(
            prop, _RULES, outcome.portfolio, bar_ts=_T0, now_utc=_T0, book=ex.book
        )
        assert dup.submitted is False
        assert ex.create_calls == 1

        rec = reconcile_state(
            exchange=ex,
            repo=repo,
            portfolio=outcome.portfolio,
            rules_by_symbol={_BTC: _RULES},
            now_utc=_T0 + timedelta(seconds=10),
        )
        assert rec.clean is True
        assert repo.get_bool_flag(FLAG_RECONCILIATION_HALTED) is False
    finally:
        repo.close()


def test_oms_partial_fill_ttl_cancel_and_rejection_and_timeout_recovery(tmp_path: Path) -> None:
    repo = SqliteStateRepository(tmp_path / "oms2.sqlite")
    ex = _FakeExchange()
    try:
        engine = ExecutionEngine(
            exchange=ex,
            repo=repo,
            exec_config=ExecutionConfig(order_ttl_seconds=4, order_poll_interval_seconds=2),
            mode="live",
            sleep_fn=lambda _: None,
        )
        pf = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0)

        # 1. Partial fill + TTL cancel releases remaining reserved cash
        ex.mode = "partial_then_open"
        prop1 = OrderProposal(
            _BTC, Side.BUY, Decimal("0.0400"), Decimal("50000"), Decimal("2000"), Decimal("47500")
        )
        out1 = engine.execute_proposal(prop1, _RULES, pf, bar_ts=_T0, now_utc=_T0, book=ex.book)
        assert out1.order.status is OrderStatus.CANCELED
        assert out1.order.filled_qty == Decimal("0.0200")
        assert out1.portfolio.reserved_usdt == Decimal("0")

        # 2. Rejection increments consecutive_rejections
        ex.mode = "reject"
        prop2 = OrderProposal(_BTC, Side.SELL, Decimal("0.0100"), Decimal("50000"), Decimal("500"))
        out2 = engine.execute_proposal(
            prop2,
            _RULES,
            out1.portfolio,
            bar_ts=_T0 + timedelta(hours=4),
            now_utc=_T0 + timedelta(hours=4),
            book=ex.book,
        )
        assert out2.rejected is True
        assert repo.get_flag(FLAG_CONSECUTIVE_REJECTIONS) == "1"

        # 3. Timeout after exchange accepted recovers via fetch_order_by_client_id cleanly
        ex.mode = "timeout_accepted"
        out3 = engine.execute_proposal(
            prop2,
            _RULES,
            out2.portfolio,
            bar_ts=_T0 + timedelta(hours=8),
            now_utc=_T0 + timedelta(hours=8),
            book=ex.book,
        )
        assert out3.order.status is OrderStatus.FILLED
        assert repo.get_flag(FLAG_CONSECUTIVE_REJECTIONS) == "0"
    finally:
        repo.close()


def test_reconcile_mismatch_and_flatten_all(tmp_path: Path) -> None:
    repo = SqliteStateRepository(tmp_path / "oms3.sqlite")
    ex = _FakeExchange()
    try:
        engine = ExecutionEngine(
            exchange=ex,
            repo=repo,
            exec_config=ExecutionConfig(order_ttl_seconds=4, order_poll_interval_seconds=2),
            mode="live",
            sleep_fn=lambda _: None,
        )
        pf = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0)
        prop = OrderProposal(
            _BTC, Side.BUY, Decimal("0.0400"), Decimal("50000"), Decimal("2000"), Decimal("47500")
        )
        out = engine.execute_proposal(prop, _RULES, pf, bar_ts=_T0, now_utc=_T0, book=ex.book)

        # Simulate unexpected manual withdrawal on exchange -> reconcile detects mismatch & halts
        ex.balances["BTC"] = Decimal("0.0100")
        bad_rec = reconcile_state(
            exchange=ex,
            repo=repo,
            portfolio=out.portfolio,
            rules_by_symbol={_BTC: _RULES},
            now_utc=_T0 + timedelta(hours=1),
        )
        assert bad_rec.clean is False
        assert repo.get_bool_flag(FLAG_RECONCILIATION_HALTED) is True

        # Restore balance and test flatten_all
        ex.balances["BTC"] = out.portfolio.positions[_BTC].qty
        flat = flatten_all(
            exchange=ex,
            repo=repo,
            engine=engine,
            portfolio=out.portfolio,
            rules_by_symbol={_BTC: _RULES},
            now_utc=_T0 + timedelta(hours=2),
        )
        assert repo.get_bool_flag(FLAG_KILL_SWITCH_ACTIVE) is True
        assert len(flat.sell_outcomes) == 1
        assert _BTC not in flat.portfolio.positions
    finally:
        repo.close()
