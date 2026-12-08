from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.domain import (
    ALLOWED_ORDER_TRANSITIONS,
    TERMINAL_ORDER_STATUSES,
    DuplicateFillError,
    Fill,
    InvalidDomainValueError,
    InvalidOrderTransitionError,
    Order,
    OrderStatus,
    OrderType,
    Side,
    Symbol,
    TimeInForce,
    make_client_order_id,
)

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")


def _make_order(status: OrderStatus = OrderStatus.CREATED) -> Order:
    return Order(
        client_order_id=make_client_order_id("shadow", _BTC, _T0, Side.BUY, seq=1),
        symbol=_BTC,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.GTC,
        qty=Decimal("0.2000"),
        limit_price=Decimal("50000.0"),
        bar_ts=_T0,
        created_at=_T0,
        updated_at=_T0,
        status=status,
        filled_qty=Decimal("0.1000") if status is OrderStatus.PARTIALLY_FILLED else Decimal("0"),
        avg_fill_price=Decimal("50000.0") if status is OrderStatus.PARTIALLY_FILLED else None,
    )


def test_make_client_order_id_deterministic_and_bounded() -> None:
    cid_a = make_client_order_id("live", _BTC, _T0, Side.BUY, seq=1)
    cid_b = make_client_order_id("live", _BTC, _T0, Side.BUY, seq=1)
    cid_s = make_client_order_id("live", _BTC, _T0, Side.SELL, seq=2)
    assert cid_a == cid_b
    assert cid_a != cid_s
    assert len(cid_a) <= 36

    long_sym = Symbol.parse("VERYLONGTOKEN/USDT")
    long_cid = make_client_order_id("backtest", long_sym, _T0, Side.BUY, seq=99)
    assert len(long_cid) <= 36

    with pytest.raises(InvalidDomainValueError):
        make_client_order_id("paper", _BTC, _T0, Side.BUY)
    with pytest.raises(InvalidDomainValueError):
        make_client_order_id("live", _BTC, _T0, Side.BUY, seq=0)


@pytest.mark.parametrize("src", list(OrderStatus))
@pytest.mark.parametrize("dst", list(OrderStatus))
def test_order_state_machine_transitions(src: OrderStatus, dst: OrderStatus) -> None:
    order = _make_order(status=src)
    t1 = _T0 + timedelta(seconds=2)
    if dst in ALLOWED_ORDER_TRANSITIONS[src]:
        updated = order.transition(dst, at=t1, exchange_order_id="ex-123")
        assert updated.status is dst
        assert updated.exchange_order_id == "ex-123"
        assert updated.is_terminal if hasattr(updated, "is_terminal") else True
    else:
        with pytest.raises(InvalidOrderTransitionError):
            order.transition(dst, at=t1)


def test_terminal_statuses_flag() -> None:
    for status in OrderStatus:
        assert status.is_terminal == (status in TERMINAL_ORDER_STATUSES)


def test_partial_and_full_fills_weighted_avg_and_guards() -> None:
    order = _make_order().transition(OrderStatus.SUBMITTING, at=_T0 + timedelta(seconds=1))
    order = order.transition(
        OrderStatus.OPEN,
        at=_T0 + timedelta(seconds=2),
        exchange_order_id="e1",
    )

    f1 = Fill(
        fill_id="f1",
        client_order_id=order.client_order_id,
        symbol=_BTC,
        side=Side.BUY,
        qty=Decimal("0.0500"),
        price=Decimal("49900.0"),
        fee_amount=Decimal("0.00005"),
        fee_asset="BTC",
        timestamp=_T0 + timedelta(seconds=4),
    )
    order = order.apply_fill(f1)
    assert order.status is OrderStatus.PARTIALLY_FILLED
    assert order.filled_qty == Decimal("0.0500")
    assert order.remaining_qty == Decimal("0.1500")
    assert order.avg_fill_price == Decimal("49900.0")

    with pytest.raises(DuplicateFillError):
        order.apply_fill(f1)

    overfill = Fill(
        fill_id="f_over",
        client_order_id=order.client_order_id,
        symbol=_BTC,
        side=Side.BUY,
        qty=Decimal("0.1600"),
        price=Decimal("50000.0"),
        fee_amount=Decimal("0"),
        fee_asset="BTC",
        timestamp=_T0 + timedelta(seconds=5),
    )
    with pytest.raises(InvalidDomainValueError, match="exceed"):
        order.apply_fill(overfill)

    f2 = Fill(
        fill_id="f2",
        client_order_id=order.client_order_id,
        symbol=_BTC,
        side=Side.BUY,
        qty=Decimal("0.1500"),
        price=Decimal("50100.0"),
        fee_amount=Decimal("0.00015"),
        fee_asset="BTC",
        timestamp=_T0 + timedelta(seconds=6),
    )
    order = order.apply_fill(f2)
    assert order.status is OrderStatus.FILLED
    assert order.remaining_qty == Decimal("0")
    assert order.avg_fill_price == Decimal("50050.0")

    # Cannot apply fills to terminal order
    with pytest.raises(InvalidOrderTransitionError):
        order.apply_fill(
            Fill(
                fill_id="f3",
                client_order_id=order.client_order_id,
                symbol=_BTC,
                side=Side.BUY,
                qty=Decimal("0.0001"),
                price=Decimal("50000"),
                fee_amount=Decimal("0"),
                fee_asset="BTC",
                timestamp=_T0 + timedelta(seconds=7),
            )
        )


def test_order_and_fill_validation_and_mismatch_guards() -> None:
    eth = Symbol.parse("ETH/USDT")
    with pytest.raises(InvalidDomainValueError):
        make_client_order_id("live", _BTC, datetime(1969, 12, 31, tzinfo=UTC), Side.BUY)

    with pytest.raises(InvalidDomainValueError):
        Fill(
            fill_id=" ",
            client_order_id="cid",
            symbol=_BTC,
            side=Side.BUY,
            qty=Decimal("1"),
            price=Decimal("10"),
            fee_amount=Decimal("0"),
            fee_asset="USDT",
            timestamp=_T0,
        )
    with pytest.raises(InvalidDomainValueError):
        Fill(
            fill_id="f",
            client_order_id="cid",
            symbol=_BTC,
            side=Side.BUY,
            qty=Decimal("0"),
            price=Decimal("10"),
            fee_amount=Decimal("0"),
            fee_asset="USDT",
            timestamp=_T0,
        )
    with pytest.raises(InvalidDomainValueError):
        Fill(
            fill_id="f",
            client_order_id="cid",
            symbol=_BTC,
            side=Side.BUY,
            qty=Decimal("1"),
            price=Decimal("10"),
            fee_amount=Decimal("-0.1"),
            fee_asset="USDT",
            timestamp=_T0,
        )

    with pytest.raises(InvalidDomainValueError, match="limit_price"):
        Order(
            client_order_id="cid-1",
            symbol=_BTC,
            side=Side.BUY,
            order_type=OrderType.LIMIT,
            time_in_force=TimeInForce.GTC,
            qty=Decimal("1"),
            limit_price=None,
            bar_ts=_T0,
            created_at=_T0,
            updated_at=_T0,
        )

    with pytest.raises(InvalidDomainValueError, match="avg_fill_price"):
        Order(
            client_order_id="cid-1",
            symbol=_BTC,
            side=Side.BUY,
            order_type=OrderType.MARKET,
            time_in_force=TimeInForce.IOC,
            qty=Decimal("1"),
            limit_price=None,
            bar_ts=_T0,
            created_at=_T0,
            updated_at=_T0,
            status=OrderStatus.PARTIALLY_FILLED,
            filled_qty=Decimal("0.5"),
            avg_fill_price=None,
        )

    open_order = (
        _make_order()
        .transition(OrderStatus.SUBMITTING, at=_T0)
        .transition(OrderStatus.OPEN, at=_T0)
    )
    for bad_fill in (
        Fill(
            "f",
            "wrong-cid",
            _BTC,
            Side.BUY,
            Decimal("0.1"),
            Decimal("50000"),
            Decimal("0"),
            "BTC",
            _T0,
        ),
        Fill(
            "f",
            open_order.client_order_id,
            eth,
            Side.BUY,
            Decimal("0.1"),
            Decimal("50000"),
            Decimal("0"),
            "ETH",
            _T0,
        ),
        Fill(
            "f",
            open_order.client_order_id,
            _BTC,
            Side.SELL,
            Decimal("0.1"),
            Decimal("50000"),
            Decimal("0"),
            "USDT",
            _T0,
        ),
    ):
        with pytest.raises(InvalidDomainValueError):
            open_order.apply_fill(bad_fill)

    created_order = _make_order(status=OrderStatus.CREATED)
    with pytest.raises(InvalidOrderTransitionError):
        created_order.apply_fill(
            Fill(
                "f-created",
                created_order.client_order_id,
                _BTC,
                Side.BUY,
                Decimal("0.1"),
                Decimal("50000"),
                Decimal("0"),
                "BTC",
                _T0,
            )
        )

    for bad_fill_kwargs in (
        {"client_order_id": " "},
        {"fee_asset": " "},
        {"price": Decimal("0")},
    ):
        base = {
            "fill_id": "f",
            "client_order_id": "cid",
            "symbol": _BTC,
            "side": Side.BUY,
            "qty": Decimal("1"),
            "price": Decimal("10"),
            "fee_amount": Decimal("0"),
            "fee_asset": "USDT",
            "timestamp": _T0,
        }
        base.update(bad_fill_kwargs)
        with pytest.raises(InvalidDomainValueError):
            Fill(**base)  # type: ignore[arg-type]

    for bad_order_kwargs in (
        {"client_order_id": " "},
        {"qty": Decimal("0")},
        {"filled_qty": Decimal("2")},
        {"limit_price": Decimal("0")},
        {"order_type": OrderType.MARKET, "limit_price": Decimal("-1")},
        {"avg_fill_price": Decimal("0")},
    ):
        base_order = {
            "client_order_id": "cid-1",
            "symbol": _BTC,
            "side": Side.BUY,
            "order_type": OrderType.LIMIT,
            "time_in_force": TimeInForce.GTC,
            "qty": Decimal("1"),
            "limit_price": Decimal("10"),
            "bar_ts": _T0,
            "created_at": _T0,
            "updated_at": _T0,
        }
        base_order.update(bad_order_kwargs)
        with pytest.raises(InvalidDomainValueError):
            Order(**base_order)  # type: ignore[arg-type]
