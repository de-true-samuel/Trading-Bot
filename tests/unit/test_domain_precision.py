from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from bot.domain import (
    InvalidDomainValueError,
    MarketRules,
    Side,
    Symbol,
    floor_to_step,
    is_multiple_of_step,
    quantize_price,
    quantize_qty,
    validate_order_filters,
)

_STEPS = st.sampled_from(
    [
        Decimal("0.000001"),
        Decimal("0.0001"),
        Decimal("0.001"),
        Decimal("0.01"),
        Decimal("0.05"),
        Decimal("0.25"),
        Decimal("1"),
        Decimal("5"),
    ]
)

_VALUES = st.decimals(
    min_value=Decimal("0"),
    max_value=Decimal("1000000"),
    allow_nan=False,
    allow_infinity=False,
    places=8,
)


@given(value=_VALUES, step=_STEPS)
def test_floor_to_step_properties(value: Decimal, step: Decimal) -> None:
    floored = floor_to_step(value, step)
    assert Decimal("0") <= floored <= value
    assert value - floored < step
    assert is_multiple_of_step(floored, step)


def test_floor_to_step_high_precision_boundary() -> None:
    val = Decimal("0.29999999999999999999999999999")
    step = Decimal("0.3")
    floored = floor_to_step(val, step)
    assert floored == Decimal("0.0")
    assert floored <= val

    with pytest.raises(InvalidDomainValueError):
        floor_to_step(Decimal("-1"), Decimal("0.1"))
    with pytest.raises(InvalidDomainValueError):
        floor_to_step(Decimal("1"), Decimal("0"))


def test_quantize_and_validate_order_filters() -> None:
    rules = MarketRules(
        symbol=Symbol.parse("BTC/USDT"),
        step_size=Decimal("0.0001"),
        tick_size=Decimal("0.1"),
        min_amount=Decimal("0.0001"),
        min_cost=Decimal("10"),
        active=True,
    )

    q = quantize_qty(Decimal("0.12349"), rules)
    p_buy = quantize_price(Decimal("50000.99"), rules, Side.BUY)
    p_sell = quantize_price(Decimal("49999.99"), rules, Side.SELL)
    assert q == Decimal("0.1234")
    assert p_buy == Decimal("50000.9")
    assert p_sell == Decimal("49999.9")

    ok = validate_order_filters(q, p_buy, rules)
    assert ok.valid is True
    assert ok.reason is None

    # Fails 1.05 * min_cost safety margin (10.50) even though notional >= 10.00
    low_cost = validate_order_filters(Decimal("0.0002"), Decimal("50000.0"), rules)
    assert low_cost.valid is False
    assert low_cost.reason is not None
    assert "min_cost" in low_cost.reason

    # Fails min_amount
    tiny = validate_order_filters(Decimal("0.0000"), Decimal("50000.0"), rules)
    assert tiny.valid is False

    # Fails step alignment if raw unquantized qty passed
    unaligned = validate_order_filters(Decimal("0.12345"), Decimal("50000.0"), rules)
    assert unaligned.valid is False
    assert unaligned.reason is not None
    assert "step_size" in unaligned.reason

    # Fails inactive market
    inactive = MarketRules(
        symbol=rules.symbol,
        step_size=rules.step_size,
        tick_size=rules.tick_size,
        min_amount=rules.min_amount,
        min_cost=rules.min_cost,
        active=False,
    )
    assert validate_order_filters(q, p_buy, inactive).valid is False

    # Fails price <= 0, bad tick alignment, qty < min_amount, and invalid cost_safety_mult
    assert validate_order_filters(q, Decimal("0"), rules).valid is False
    assert validate_order_filters(q, Decimal("50000.05"), rules).valid is False
    strict_min = MarketRules(
        symbol=rules.symbol,
        step_size=Decimal("0.0001"),
        tick_size=Decimal("0.1"),
        min_amount=Decimal("0.0100"),
        min_cost=Decimal("10"),
    )
    min_amt_res = validate_order_filters(Decimal("0.0050"), Decimal("50000.0"), strict_min)
    assert min_amt_res.valid is False
    assert min_amt_res.reason is not None
    assert "min_amount" in min_amt_res.reason

    with pytest.raises(InvalidDomainValueError, match="cost_safety_mult"):
        validate_order_filters(q, p_buy, rules, cost_safety_mult=Decimal("0.99"))
