"""Exact Decimal precision quantization and exchange filter validation."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal, localcontext

from bot.domain.errors import InvalidDomainValueError
from bot.domain.models import MarketRules, Side, ensure_finite_decimal

_ZERO = Decimal("0")


@dataclass(frozen=True, slots=True)
class OrderFilterResult:
    """Outcome of validating quantized quantity and price against MarketRules."""

    valid: bool
    reason: str | None
    qty: Decimal
    price: Decimal
    notional: Decimal


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Floor a non-negative Decimal down to an exact integer multiple of step."""
    val = ensure_finite_decimal(value, "value")
    stp = ensure_finite_decimal(step, "step")
    if stp <= _ZERO:
        raise InvalidDomainValueError(f"step must be strictly positive; got {stp}")
    if val < _ZERO:
        raise InvalidDomainValueError(f"value must be non-negative; got {val}")

    with localcontext() as ctx:
        ctx.rounding = ROUND_DOWN
        units = (val / stp).to_integral_value(rounding=ROUND_DOWN)
    floored = units * stp
    while floored > val and units > _ZERO:
        units -= Decimal("1")
        floored = units * stp
    # Normalize representation to match step's decimal scale when step has fractional digits.
    step_norm = stp.normalize()
    exp = step_norm.as_tuple().exponent
    if isinstance(exp, int) and exp < 0:
        return floored.quantize(step_norm, rounding=ROUND_DOWN)
    return floored


def quantize_qty(qty: Decimal, rules: MarketRules) -> Decimal:
    """Floor order quantity down to the symbol's exchange step_size."""
    return floor_to_step(qty, rules.step_size)


def quantize_price(price: Decimal, rules: MarketRules, side: Side) -> Decimal:
    """Quantize limit price down to tick_size for both BUY and SELL per spec §4.7."""
    _ = side
    return floor_to_step(price, rules.tick_size)


def is_multiple_of_step(value: Decimal, step: Decimal) -> bool:
    """Return True if value is an exact integer multiple of step."""
    val = ensure_finite_decimal(value, "value")
    stp = ensure_finite_decimal(step, "step")
    if stp <= _ZERO or val < _ZERO:
        return False
    return (val % stp) == _ZERO


def validate_order_filters(
    qty: Decimal,
    price: Decimal,
    rules: MarketRules,
    *,
    cost_safety_mult: Decimal = Decimal("1.05"),
) -> OrderFilterResult:
    """Verify an already-quantized (qty, price) satisfies all MarketRules limits."""
    q = ensure_finite_decimal(qty, "qty")
    p = ensure_finite_decimal(price, "price")
    mult = ensure_finite_decimal(cost_safety_mult, "cost_safety_mult")
    if mult < Decimal("1"):
        raise InvalidDomainValueError(f"cost_safety_mult must be >= 1; got {mult}")

    notional = q * p

    if not rules.active:
        return OrderFilterResult(
            valid=False,
            reason=f"market {rules.symbol} is inactive",
            qty=q,
            price=p,
            notional=notional,
        )
    if q <= _ZERO:
        return OrderFilterResult(
            valid=False,
            reason="quantity must be > 0",
            qty=q,
            price=p,
            notional=notional,
        )
    if p <= _ZERO:
        return OrderFilterResult(
            valid=False,
            reason="price must be > 0",
            qty=q,
            price=p,
            notional=notional,
        )
    if not is_multiple_of_step(q, rules.step_size):
        return OrderFilterResult(
            valid=False,
            reason=f"quantity {q} is not a multiple of step_size {rules.step_size}",
            qty=q,
            price=p,
            notional=notional,
        )
    if not is_multiple_of_step(p, rules.tick_size):
        return OrderFilterResult(
            valid=False,
            reason=f"price {p} is not a multiple of tick_size {rules.tick_size}",
            qty=q,
            price=p,
            notional=notional,
        )
    if q < rules.min_amount:
        return OrderFilterResult(
            valid=False,
            reason=f"quantity {q} < min_amount {rules.min_amount}",
            qty=q,
            price=p,
            notional=notional,
        )
    required_cost = rules.min_cost * mult
    if notional < required_cost:
        return OrderFilterResult(
            valid=False,
            reason=f"notional {notional} < required min_cost {required_cost}",
            qty=q,
            price=p,
            notional=notional,
        )
    return OrderFilterResult(
        valid=True,
        reason=None,
        qty=q,
        price=p,
        notional=notional,
    )
