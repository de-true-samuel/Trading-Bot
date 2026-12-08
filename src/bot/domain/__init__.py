"""Pure zero-I/O financial domain primitives, precision rules, OMS, and portfolio math."""

from __future__ import annotations

from bot.domain.errors import (
    DomainError,
    DuplicateFillError,
    InsufficientBalanceError,
    InvalidDomainValueError,
    InvalidOrderTransitionError,
)
from bot.domain.models import (
    Candle,
    MarketRules,
    OrderType,
    Side,
    Symbol,
    Timeframe,
    TimeInForce,
    ensure_finite_decimal,
    ensure_utc,
    is_timeframe_aligned,
)
from bot.domain.orders import (
    ACTIVE_ORDER_STATUSES,
    ALLOWED_ORDER_TRANSITIONS,
    TERMINAL_ORDER_STATUSES,
    Fill,
    Order,
    OrderStatus,
    make_client_order_id,
)
from bot.domain.portfolio import DustBalance, PortfolioState, Position
from bot.domain.precision import (
    OrderFilterResult,
    floor_to_step,
    is_multiple_of_step,
    quantize_price,
    quantize_qty,
    validate_order_filters,
)

__all__ = [
    "ACTIVE_ORDER_STATUSES",
    "ALLOWED_ORDER_TRANSITIONS",
    "TERMINAL_ORDER_STATUSES",
    "Candle",
    "DomainError",
    "DuplicateFillError",
    "DustBalance",
    "Fill",
    "InsufficientBalanceError",
    "InvalidDomainValueError",
    "InvalidOrderTransitionError",
    "MarketRules",
    "Order",
    "OrderFilterResult",
    "OrderStatus",
    "OrderType",
    "PortfolioState",
    "Position",
    "Side",
    "Symbol",
    "TimeInForce",
    "Timeframe",
    "ensure_finite_decimal",
    "ensure_utc",
    "floor_to_step",
    "is_multiple_of_step",
    "is_timeframe_aligned",
    "make_client_order_id",
    "quantize_price",
    "quantize_qty",
    "validate_order_filters",
]
