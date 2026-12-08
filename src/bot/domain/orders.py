"""Order lifecycle state machine, fills, and deterministic clientOrderId generation."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from bot.domain.errors import (
    DuplicateFillError,
    InvalidDomainValueError,
    InvalidOrderTransitionError,
)
from bot.domain.models import (
    OrderType,
    Side,
    Symbol,
    TimeInForce,
    ensure_finite_decimal,
    ensure_utc,
)

_ZERO = Decimal("0")
_MODE_CODES: dict[str, str] = {
    "backtest": "bt",
    "shadow": "sh",
    "live": "lv",
}


class OrderStatus(StrEnum):
    """Explicit order lifecycle states."""

    CREATED = "CREATED"
    SUBMITTING = "SUBMITTING"
    OPEN = "OPEN"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    UNKNOWN_NEEDS_RECONCILE = "UNKNOWN_NEEDS_RECONCILE"

    @property
    def is_terminal(self) -> bool:
        """Return True if no further transitions are valid from this state."""
        return self in TERMINAL_ORDER_STATUSES


TERMINAL_ORDER_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.FILLED,
        OrderStatus.CANCELED,
        OrderStatus.REJECTED,
        OrderStatus.EXPIRED,
    }
)

ACTIVE_ORDER_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.CREATED,
        OrderStatus.SUBMITTING,
        OrderStatus.OPEN,
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.UNKNOWN_NEEDS_RECONCILE,
    }
)

ALLOWED_ORDER_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.CREATED: frozenset(
        {
            OrderStatus.SUBMITTING,
            OrderStatus.CANCELED,
            OrderStatus.REJECTED,
            OrderStatus.UNKNOWN_NEEDS_RECONCILE,
        }
    ),
    OrderStatus.SUBMITTING: frozenset(
        {
            OrderStatus.OPEN,
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.REJECTED,
            OrderStatus.EXPIRED,
            OrderStatus.UNKNOWN_NEEDS_RECONCILE,
        }
    ),
    OrderStatus.OPEN: frozenset(
        {
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.REJECTED,
            OrderStatus.EXPIRED,
            OrderStatus.UNKNOWN_NEEDS_RECONCILE,
        }
    ),
    OrderStatus.PARTIALLY_FILLED: frozenset(
        {
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.EXPIRED,
            OrderStatus.UNKNOWN_NEEDS_RECONCILE,
        }
    ),
    OrderStatus.UNKNOWN_NEEDS_RECONCILE: frozenset(
        {
            OrderStatus.OPEN,
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.REJECTED,
            OrderStatus.EXPIRED,
        }
    ),
    OrderStatus.FILLED: frozenset(),
    OrderStatus.CANCELED: frozenset(),
    OrderStatus.REJECTED: frozenset(),
    OrderStatus.EXPIRED: frozenset(),
}


def make_client_order_id(
    mode: str,
    symbol: Symbol,
    bar_ts: datetime,
    side: Side,
    seq: int = 1,
) -> str:
    """Build a deterministic clientOrderId <= 36 chars for idempotent submission."""
    mode_code = _MODE_CODES.get(mode)
    if mode_code is None:
        raise InvalidDomainValueError(f"unsupported mode for clientOrderId: {mode!r}")
    if seq < 1 or seq > 99:
        raise InvalidDomainValueError(f"seq must be in [1, 99]; got {seq}")

    utc_bar = ensure_utc(bar_ts)
    bar_epoch = int(utc_bar.timestamp())
    if bar_epoch < 0:
        raise InvalidDomainValueError(f"bar_ts epoch must be non-negative; got {utc_bar!r}")

    sym_code = symbol.code
    if len(sym_code) > 10:
        digest = hashlib.sha256(sym_code.encode("utf-8")).hexdigest()[:4]
        sym_code = f"{sym_code[:6]}{digest}"

    side_code = "b" if side is Side.BUY else "s"
    cid = f"tb-{mode_code}-{sym_code}-{bar_epoch}-{side_code}-{seq:02d}"
    if len(cid) > 36:
        raise InvalidDomainValueError(f"generated clientOrderId exceeds 36 chars: {cid}")
    return cid


@dataclass(frozen=True, slots=True)
class Fill:
    """Immutable single trade execution fill."""

    fill_id: str
    client_order_id: str
    symbol: Symbol
    side: Side
    qty: Decimal
    price: Decimal
    fee_amount: Decimal
    fee_asset: str
    timestamp: datetime

    def __post_init__(self) -> None:
        if not self.fill_id.strip():
            raise InvalidDomainValueError("fill_id must be non-empty")
        if not self.client_order_id.strip():
            raise InvalidDomainValueError("client_order_id must be non-empty")
        if not self.fee_asset.strip():
            raise InvalidDomainValueError("fee_asset must be non-empty")
        q = ensure_finite_decimal(self.qty, "qty")
        p = ensure_finite_decimal(self.price, "price")
        fee = ensure_finite_decimal(self.fee_amount, "fee_amount")
        if q <= _ZERO:
            raise InvalidDomainValueError(f"fill qty must be > 0; got {q}")
        if p <= _ZERO:
            raise InvalidDomainValueError(f"fill price must be > 0; got {p}")
        if fee < _ZERO:
            raise InvalidDomainValueError(f"fill fee_amount cannot be negative; got {fee}")
        object.__setattr__(self, "fee_asset", self.fee_asset.strip().upper())
        object.__setattr__(self, "timestamp", ensure_utc(self.timestamp))

    @property
    def quote_notional(self) -> Decimal:
        """Return gross quote value (qty * price)."""
        return self.qty * self.price


@dataclass(frozen=True, slots=True)
class Order:
    """Immutable order entity enforcing valid lifecycle transitions and fill accounting."""

    client_order_id: str
    symbol: Symbol
    side: Side
    order_type: OrderType
    time_in_force: TimeInForce
    qty: Decimal
    limit_price: Decimal | None
    bar_ts: datetime
    created_at: datetime
    updated_at: datetime
    status: OrderStatus = OrderStatus.CREATED
    exchange_order_id: str | None = None
    filled_qty: Decimal = _ZERO
    avg_fill_price: Decimal | None = None
    applied_fill_ids: frozenset[str] = frozenset()
    stop_price: Decimal | None = None

    def __post_init__(self) -> None:
        if not self.client_order_id.strip():
            raise InvalidDomainValueError("client_order_id must be non-empty")
        q = ensure_finite_decimal(self.qty, "qty")
        filled = ensure_finite_decimal(self.filled_qty, "filled_qty")
        if q <= _ZERO:
            raise InvalidDomainValueError(f"order qty must be > 0; got {q}")
        if filled < _ZERO or filled > q:
            raise InvalidDomainValueError(
                f"filled_qty ({filled}) must satisfy 0 <= filled_qty <= qty ({q})"
            )
        if self.order_type in {OrderType.LIMIT, OrderType.STOP_LIMIT}:
            if self.limit_price is None:
                raise InvalidDomainValueError(f"{self.order_type.value} order requires limit_price")
            lp = ensure_finite_decimal(self.limit_price, "limit_price")
            if lp <= _ZERO:
                raise InvalidDomainValueError(f"limit_price must be > 0; got {lp}")
        elif self.limit_price is not None:
            lp = ensure_finite_decimal(self.limit_price, "limit_price")
            if lp <= _ZERO:
                raise InvalidDomainValueError(f"limit_price must be > 0; got {lp}")

        if self.order_type is OrderType.STOP_LIMIT:
            if self.stop_price is None:
                raise InvalidDomainValueError("STOP_LIMIT order requires stop_price")
            sp = ensure_finite_decimal(self.stop_price, "stop_price")
            if sp <= _ZERO:
                raise InvalidDomainValueError(f"stop_price must be > 0; got {sp}")
        elif self.stop_price is not None:
            sp = ensure_finite_decimal(self.stop_price, "stop_price")
            if sp <= _ZERO:
                raise InvalidDomainValueError(f"stop_price must be > 0; got {sp}")

        if self.avg_fill_price is not None:
            ap = ensure_finite_decimal(self.avg_fill_price, "avg_fill_price")
            if ap <= _ZERO:
                raise InvalidDomainValueError(f"avg_fill_price must be > 0; got {ap}")
        if filled > _ZERO and self.avg_fill_price is None:
            raise InvalidDomainValueError("avg_fill_price is required when filled_qty > 0")

        object.__setattr__(self, "bar_ts", ensure_utc(self.bar_ts))
        object.__setattr__(self, "created_at", ensure_utc(self.created_at))
        object.__setattr__(self, "updated_at", ensure_utc(self.updated_at))

    @property
    def remaining_qty(self) -> Decimal:
        """Return unfilled order quantity."""
        return self.qty - self.filled_qty

    def transition(
        self,
        target: OrderStatus,
        *,
        at: datetime,
        exchange_order_id: str | None = None,
    ) -> Order:
        """Transition order to target status if permitted by the state machine."""
        allowed = ALLOWED_ORDER_TRANSITIONS[self.status]
        if target not in allowed:
            raise InvalidOrderTransitionError(
                f"cannot transition order {self.client_order_id} from {self.status} to {target}"
            )
        utc_at = ensure_utc(at)
        ex_id = exchange_order_id if exchange_order_id is not None else self.exchange_order_id
        return replace(
            self,
            status=target,
            updated_at=utc_at,
            exchange_order_id=ex_id,
        )

    def apply_fill(self, fill: Fill, *, at: datetime | None = None) -> Order:
        """Apply an execution fill and update filled_qty, avg_fill_price, and status."""
        if fill.client_order_id != self.client_order_id:
            raise InvalidDomainValueError(
                f"fill client_order_id {fill.client_order_id!r} != order {self.client_order_id!r}"
            )
        if fill.symbol != self.symbol:
            raise InvalidDomainValueError(
                f"fill symbol {fill.symbol} != order symbol {self.symbol}"
            )
        if fill.side is not self.side:
            raise InvalidDomainValueError(f"fill side {fill.side} != order side {self.side}")
        if fill.fill_id in self.applied_fill_ids:
            raise DuplicateFillError(
                f"fill {fill.fill_id!r} already applied to order {self.client_order_id!r}"
            )
        if self.status.is_terminal:
            raise InvalidOrderTransitionError(
                f"cannot apply fill to terminal order {self.client_order_id} ({self.status})"
            )

        new_filled = self.filled_qty + fill.qty
        if new_filled > self.qty:
            raise InvalidDomainValueError(
                f"fill qty {fill.qty} would exceed order qty {self.qty} (filled={self.filled_qty})"
            )

        target_status = (
            OrderStatus.FILLED if new_filled == self.qty else OrderStatus.PARTIALLY_FILLED
        )
        if target_status not in ALLOWED_ORDER_TRANSITIONS[self.status]:
            raise InvalidOrderTransitionError(
                f"cannot apply fill in order state {self.status} for {self.client_order_id}"
            )

        prev_notional = (
            self.filled_qty * self.avg_fill_price if self.avg_fill_price is not None else _ZERO
        )
        new_avg = (prev_notional + fill.quote_notional) / new_filled
        utc_at = ensure_utc(at) if at is not None else fill.timestamp

        return replace(
            self,
            status=target_status,
            filled_qty=new_filled,
            avg_fill_price=new_avg,
            applied_fill_ids=self.applied_fill_ids | {fill.fill_id},
            updated_at=utc_at,
        )
