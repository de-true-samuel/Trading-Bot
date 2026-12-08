"""Shadow-mode ExchangePort: live market data paired with local simulated spot fills."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal

from bot.data import MarketDataPort, OrderBookSnapshot, TickerSnapshot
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
from bot.execution import AccountBalance, ExchangeOrderResult, ExchangeRejectedError

_ZERO = Decimal("0")
_BPS_DIVISOR = Decimal("10000")


class ShadowExchangePort:
    """Consumes live MarketDataPort quotes while simulating fills locally in memory."""

    def __init__(
        self,
        *,
        market_data: MarketDataPort,
        initial_cash_usdt: Decimal,
        fee_bps: Decimal = Decimal("10"),
        quote_currency: str = "USDT",
        market_rules: Mapping[Symbol, MarketRules] | None = None,
    ) -> None:
        self._market_data = market_data
        self._fee_rate = fee_bps / _BPS_DIVISOR
        self._quote_currency = quote_currency.upper()
        self._market_rules = dict(market_rules) if market_rules is not None else {}
        self._free: dict[str, Decimal] = {self._quote_currency: initial_cash_usdt}
        self._used: dict[str, Decimal] = {}
        self._orders: dict[str, ExchangeOrderResult] = {}
        self._order_specs: dict[
            str, tuple[OrderType, TimeInForce, Decimal, Decimal | None, Decimal | None]
        ] = {}
        self._fills: dict[str, list[Fill]] = {}
        self._seq = 0

    def sync_from_portfolio(self, portfolio: PortfolioState) -> None:
        """Seed simulated wallet balances from persisted PortfolioState on startup."""
        self._free = {self._quote_currency: portfolio.cash_usdt}
        self._used = {self._quote_currency: portfolio.reserved_usdt}
        for sym, pos in portfolio.positions.items():
            self._free[sym.base] = self._free.get(sym.base, _ZERO) + pos.qty
        for sym, dust_bal in portfolio.dust.items():
            self._free[sym.base] = self._free.get(sym.base, _ZERO) + dust_bal.qty

    def sync_from_state(
        self,
        portfolio: PortfolioState,
        active_orders: Sequence[Order],
        fills_by_cid: Mapping[str, Sequence[Fill]] | None = None,
    ) -> None:
        """Rehydrate balances AND active orders from SQLite after a shadow restart."""
        self.sync_from_portfolio(portfolio)
        self._orders.clear()
        self._order_specs.clear()
        self._fills.clear()

        for ord_rec in active_orders:
            # Skip CREATED orders that never reached the simulated exchange
            if ord_rec.status is OrderStatus.CREATED:
                continue
            rem = ord_rec.remaining_qty
            if ord_rec.side is Side.SELL and rem > _ZERO:
                free_base = self._free.get(ord_rec.symbol.base, _ZERO)
                lock_base = min(free_base, rem)
                if lock_base > _ZERO:
                    self._free[ord_rec.symbol.base] = free_base - lock_base
                    self._used[ord_rec.symbol.base] = (
                        self._used.get(ord_rec.symbol.base, _ZERO) + lock_base
                    )
            ord_fills = tuple(
                fills_by_cid.get(ord_rec.client_order_id, ()) if fills_by_cid is not None else ()
            )
            self._fills[ord_rec.client_order_id] = list(ord_fills)
            self._order_specs[ord_rec.client_order_id] = (
                ord_rec.order_type,
                ord_rec.time_in_force,
                ord_rec.qty,
                ord_rec.limit_price,
                ord_rec.stop_price,
            )
            self._orders[ord_rec.client_order_id] = ExchangeOrderResult(
                exchange_order_id=ord_rec.exchange_order_id
                or f"shadow-rehydrated-{len(self._orders) + 1}",
                client_order_id=ord_rec.client_order_id,
                symbol=ord_rec.symbol,
                side=ord_rec.side,
                status=ord_rec.status,
                filled_qty=ord_rec.filled_qty,
                avg_fill_price=ord_rec.avg_fill_price,
                fills=ord_fills,
            )

    def load_markets(self, *, force_refresh: bool = False) -> dict[Symbol, MarketRules]:
        try:
            loaded = self._market_data.load_markets(force_refresh=force_refresh)
            if loaded:
                self._market_rules = dict(loaded)
            return loaded
        except NotImplementedError:
            return dict(self._market_rules)

    def fetch_ohlcv(
        self,
        symbol: Symbol,
        timeframe: Timeframe,
        *,
        since_ms: int | None = None,
        limit: int | None = None,
    ) -> list[Candle]:
        return self._market_data.fetch_ohlcv(symbol, timeframe, since_ms=since_ms, limit=limit)

    def fetch_order_book(self, symbol: Symbol, *, limit: int = 5) -> OrderBookSnapshot:
        return self._market_data.fetch_order_book(symbol, limit=limit)

    def fetch_ticker(self, symbol: Symbol) -> TickerSnapshot:
        ticker = self._market_data.fetch_ticker(symbol)
        self._evaluate_stop_triggers(symbol, ticker.last, ticker.timestamp)
        return ticker

    def _evaluate_stop_triggers(self, symbol: Symbol, last_price: Decimal, ts: datetime) -> None:
        for cid, order_res in list(self._orders.items()):
            if order_res.status.is_terminal or order_res.symbol != symbol:
                continue
            spec = self._order_specs.get(cid)
            if spec is None or spec[0] is not OrderType.STOP_LIMIT:
                continue
            _, _, qty, limit_price, stop_price = spec
            if stop_price is None or last_price > stop_price:
                continue
            fill_price = max(last_price, limit_price) if limit_price is not None else last_price
            rem = qty - order_res.filled_qty
            if rem <= _ZERO:
                continue
            self._seq += 1
            gross_quote = rem * fill_price
            fee_quote = gross_quote * self._fee_rate
            net_quote = gross_quote - fee_quote
            used_base = self._used.get(symbol.base, _ZERO)
            unlock = min(used_base, rem)
            self._used[symbol.base] = used_base - unlock
            if unlock < rem:
                self._free[symbol.base] = max(
                    _ZERO, self._free.get(symbol.base, _ZERO) - (rem - unlock)
                )
            self._free[symbol.quote] = self._free.get(symbol.quote, _ZERO) + net_quote
            fill = Fill(
                fill_id=f"sh-fill-{self._seq}",
                client_order_id=cid,
                symbol=symbol,
                side=Side.SELL,
                qty=rem,
                price=fill_price,
                fee_amount=fee_quote,
                fee_asset=symbol.quote,
                timestamp=ts,
            )
            self._fills.setdefault(cid, []).append(fill)
            self._orders[cid] = ExchangeOrderResult(
                exchange_order_id=order_res.exchange_order_id,
                client_order_id=cid,
                symbol=symbol,
                side=Side.SELL,
                status=OrderStatus.FILLED,
                filled_qty=qty,
                avg_fill_price=fill_price,
                fills=tuple(self._fills[cid]),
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
        """Simulate order placement against live top-of-book order book quotes."""
        self._seq += 1
        ex_id = f"shadow-{self._seq}"
        now = datetime.now(UTC)

        if order_type is OrderType.STOP_LIMIT:
            if side is not Side.SELL or stop_price is None or price is None:
                raise ExchangeRejectedError("STOP_LIMIT requires SELL, price, and stop_price")
            avail_base = self._free.get(symbol.base, _ZERO)
            if avail_base < qty:
                raise ExchangeRejectedError(
                    f"shadow insufficient {symbol.base} for stop: need={qty}, free={avail_base}"
                )
            self._free[symbol.base] = avail_base - qty
            self._used[symbol.base] = self._used.get(symbol.base, _ZERO) + qty
            self._order_specs[client_order_id] = (
                order_type,
                time_in_force,
                qty,
                price,
                stop_price,
            )
            res = ExchangeOrderResult(
                exchange_order_id=ex_id,
                client_order_id=client_order_id,
                symbol=symbol,
                side=side,
                status=OrderStatus.OPEN,
                filled_qty=_ZERO,
                avg_fill_price=None,
            )
            self._orders[client_order_id] = res
            self._fills[client_order_id] = []
            return res

        book = self._market_data.fetch_order_book(symbol, limit=5)

        if side is Side.BUY:
            need_quote = qty * (price if price is not None else book.best_ask)
            avail_quote = self._free.get(symbol.quote, _ZERO)
            if avail_quote < need_quote:
                raise ExchangeRejectedError(
                    f"shadow insufficient {symbol.quote}: need={need_quote}, free={avail_quote}"
                )
            fills_immediately = order_type is OrderType.MARKET or (
                price is not None and price >= book.best_ask
            )
            fill_price = book.best_ask
        else:
            avail_base = self._free.get(symbol.base, _ZERO)
            if avail_base < qty:
                raise ExchangeRejectedError(
                    f"shadow insufficient {symbol.base}: need={qty}, free={avail_base}"
                )
            fills_immediately = order_type is OrderType.MARKET or (
                price is not None and price <= book.best_bid
            )
            fill_price = book.best_bid

        self._order_specs[client_order_id] = (order_type, time_in_force, qty, price, stop_price)

        if not fills_immediately:
            if side is Side.BUY:
                lock_amt = qty * (price if price is not None else book.best_ask)
                self._free[symbol.quote] = self._free.get(symbol.quote, _ZERO) - lock_amt
                self._used[symbol.quote] = self._used.get(symbol.quote, _ZERO) + lock_amt
            else:
                self._free[symbol.base] = self._free.get(symbol.base, _ZERO) - qty
                self._used[symbol.base] = self._used.get(symbol.base, _ZERO) + qty
            res = ExchangeOrderResult(
                exchange_order_id=ex_id,
                client_order_id=client_order_id,
                symbol=symbol,
                side=side,
                status=OrderStatus.OPEN,
                filled_qty=_ZERO,
                avg_fill_price=None,
            )
            self._orders[client_order_id] = res
            self._fills[client_order_id] = []
            return res

        if side is Side.BUY:
            quote_spent = qty * fill_price
            fee_base = qty * self._fee_rate
            net_base = qty - fee_base
            self._free[symbol.quote] = self._free.get(symbol.quote, _ZERO) - quote_spent
            self._free[symbol.base] = self._free.get(symbol.base, _ZERO) + net_base
            fill = Fill(
                fill_id=f"sh-fill-{self._seq}",
                client_order_id=client_order_id,
                symbol=symbol,
                side=Side.BUY,
                qty=qty,
                price=fill_price,
                fee_amount=fee_base,
                fee_asset=symbol.base,
                timestamp=now,
            )
        else:
            gross_quote = qty * fill_price
            fee_quote = gross_quote * self._fee_rate
            net_quote = gross_quote - fee_quote
            self._free[symbol.base] = self._free.get(symbol.base, _ZERO) - qty
            self._free[symbol.quote] = self._free.get(symbol.quote, _ZERO) + net_quote
            fill = Fill(
                fill_id=f"sh-fill-{self._seq}",
                client_order_id=client_order_id,
                symbol=symbol,
                side=Side.SELL,
                qty=qty,
                price=fill_price,
                fee_amount=fee_quote,
                fee_asset=symbol.quote,
                timestamp=now,
            )

        res = ExchangeOrderResult(
            exchange_order_id=ex_id,
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            status=OrderStatus.FILLED,
            filled_qty=qty,
            avg_fill_price=fill_price,
            fills=(fill,),
        )
        self._orders[client_order_id] = res
        self._fills[client_order_id] = [fill]
        return res

    def fetch_order_by_client_id(
        self,
        client_order_id: str,
        symbol: Symbol,
    ) -> ExchangeOrderResult | None:
        _ = symbol
        return self._orders.get(client_order_id)

    def fetch_open_orders(self, symbol: Symbol | None = None) -> list[ExchangeOrderResult]:
        return [
            o
            for o in self._orders.values()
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
        prev = self._orders[client_order_id]
        if prev.status.is_terminal:
            return prev
        spec = self._order_specs.get(client_order_id)
        if spec is not None:
            _, _, qty, price, _ = spec
            rem = qty - prev.filled_qty
            if prev.side is Side.BUY and price is not None:
                unlock = rem * price
                self._used[symbol.quote] = max(_ZERO, self._used.get(symbol.quote, _ZERO) - unlock)
                self._free[symbol.quote] = self._free.get(symbol.quote, _ZERO) + unlock
            elif prev.side is Side.SELL:
                self._used[symbol.base] = max(_ZERO, self._used.get(symbol.base, _ZERO) - rem)
                self._free[symbol.base] = self._free.get(symbol.base, _ZERO) + rem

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
        self._orders[client_order_id] = canceled
        return canceled

    def fetch_balance(self) -> AccountBalance:
        assets = set(self._free.keys()) | set(self._used.keys())
        free = {a: self._free.get(a, _ZERO) for a in assets}
        used = {a: self._used.get(a, _ZERO) for a in assets}
        total = {a: free[a] + used[a] for a in assets}
        return AccountBalance(free=free, used=used, total=total)

    def fetch_fills_for_order(
        self,
        *,
        exchange_order_id: str | None,
        client_order_id: str,
        symbol: Symbol,
    ) -> list[Fill]:
        _ = (exchange_order_id, symbol)
        return list(self._fills.get(client_order_id, []))
