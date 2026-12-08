"""Execution port protocols, exchange result types, and adapter exceptions."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from bot.data import MarketDataPort
from bot.domain import Fill, OrderStatus, OrderType, Side, Symbol, TimeInForce


class ExchangeExecutionError(Exception):
    """Base exception for exchange execution failures."""


class ExchangeTimeoutError(ExchangeExecutionError):
    """Raised when an order submission/cancel times out with ambiguous exchange state."""


class ExchangeRejectedError(ExchangeExecutionError):
    """Raised when an order is definitively rejected by the exchange."""


class ExchangeTransientError(ExchangeExecutionError):
    """Raised on transient network/5xx/rate-limit errors for idempotent operations."""


@dataclass(frozen=True, slots=True)
class ExchangeOrderResult:
    """Normalized order state returned by an ExchangePort."""

    exchange_order_id: str | None
    client_order_id: str
    symbol: Symbol
    side: Side
    status: OrderStatus
    filled_qty: Decimal
    avg_fill_price: Decimal | None
    fills: tuple[Fill, ...] = ()


@dataclass(frozen=True, slots=True)
class AccountBalance:
    """Spot wallet balances keyed by uppercase asset code."""

    free: dict[str, Decimal]
    used: dict[str, Decimal]
    total: dict[str, Decimal]


class ExchangePort(MarketDataPort, Protocol):
    """Unified market data and spot order execution port."""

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
        """Submit a new spot order to the venue."""
        ...

    def fetch_order_by_client_id(
        self,
        client_order_id: str,
        symbol: Symbol,
    ) -> ExchangeOrderResult | None:
        """Fetch an order by clientOrderId, or None if not found on exchange."""
        ...

    def fetch_open_orders(self, symbol: Symbol | None = None) -> list[ExchangeOrderResult]:
        """Fetch currently open spot orders."""
        ...

    def cancel_order(
        self,
        *,
        exchange_order_id: str | None,
        client_order_id: str,
        symbol: Symbol,
    ) -> ExchangeOrderResult:
        """Cancel an open order and return its resulting status."""
        ...

    def fetch_balance(self) -> AccountBalance:
        """Fetch current spot wallet balances."""
        ...

    def fetch_fills_for_order(
        self,
        *,
        exchange_order_id: str | None,
        client_order_id: str,
        symbol: Symbol,
    ) -> list[Fill]:
        """Fetch execution fills associated with an order."""
        ...
