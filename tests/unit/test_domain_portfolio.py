from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from bot.domain import (
    Fill,
    InsufficientBalanceError,
    MarketRules,
    PortfolioState,
    Side,
    Symbol,
)

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")
_RULES = MarketRules(
    symbol=_BTC,
    step_size=Decimal("0.0001"),
    tick_size=Decimal("0.1"),
    min_amount=Decimal("0.0001"),
    min_cost=Decimal("10"),
)


def test_reserve_and_release_cash() -> None:
    p = PortfolioState.initial(Decimal("1000"), as_of_utc=_T0)
    p = p.reserve_cash(Decimal("400"))
    assert p.cash_usdt == Decimal("600")
    assert p.reserved_usdt == Decimal("400")
    assert p.total_cash_usdt == Decimal("1000")

    with pytest.raises(InsufficientBalanceError):
        p.reserve_cash(Decimal("700"))

    p = p.release_cash(Decimal("150"))
    assert p.cash_usdt == Decimal("750")
    assert p.reserved_usdt == Decimal("250")


def test_buy_with_base_fee_and_sell_with_quote_fee() -> None:
    p = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0).reserve_cash(Decimal("5000"))

    buy = Fill(
        fill_id="b1",
        client_order_id="cid-1",
        symbol=_BTC,
        side=Side.BUY,
        qty=Decimal("0.1000"),
        price=Decimal("50000"),
        fee_amount=Decimal("0.0001"),
        fee_asset="BTC",
        timestamp=_T0,
    )
    p = p.apply_fill(buy, _RULES, initial_stop_price=Decimal("48000"))
    assert p.reserved_usdt == Decimal("0")
    assert p.cash_usdt == Decimal("5000")
    pos = p.positions[_BTC]
    assert pos.qty == Decimal("0.0999")
    assert pos.stop_price == Decimal("48000")
    assert pos.total_cost_quote == Decimal("5000")

    # Trailing stop advances monotonically
    raised = pos.with_trailing_stop(Decimal("52000"), Decimal("49500"))
    assert raised.highest_close == Decimal("52000")
    assert raised.stop_price == Decimal("49500")
    non_retracing = raised.with_trailing_stop(Decimal("51000"), Decimal("49000"))
    assert non_retracing.highest_close == Decimal("52000")
    assert non_retracing.stop_price == Decimal("49500")

    # Sell net BTC at 55000 with 0.1% USDT fee
    sell = Fill(
        fill_id="s1",
        client_order_id="cid-2",
        symbol=_BTC,
        side=Side.SELL,
        qty=Decimal("0.0999"),
        price=Decimal("55000"),
        fee_amount=Decimal("5.4945"),
        fee_asset="USDT",
        timestamp=_T0 + timedelta(hours=8),
    )
    cooldown_ts = _T0 + timedelta(hours=20)
    p = p.apply_fill(sell, _RULES, stop_exit_cooldown_until=cooldown_ts)
    assert _BTC not in p.positions
    assert _BTC not in p.dust
    assert p.cooldown_until_bar_ts[_BTC] == cooldown_ts
    # Gross = 5494.5, net = 5489.0055, cost = 5000 => realized = 489.0055
    assert p.realized_pnl_usdt == Decimal("489.0055")
    assert p.cash_usdt == Decimal("10489.0055")


def test_partial_sell_leaving_dust_closes_position_and_records_dust() -> None:
    p = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0)
    buy = Fill(
        fill_id="b1",
        client_order_id="cid-1",
        symbol=_BTC,
        side=Side.BUY,
        qty=Decimal("0.1000"),
        price=Decimal("50000"),
        fee_amount=Decimal("0"),
        fee_asset="BTC",
        timestamp=_T0,
    )
    p = p.apply_fill(buy, _RULES, initial_stop_price=Decimal("47000"))

    # Leave 0.0001 BTC * 50000 = 5 USDT (< min_cost 10 USDT) -> reclassified as DUST
    sell = Fill(
        fill_id="s1",
        client_order_id="cid-2",
        symbol=_BTC,
        side=Side.SELL,
        qty=Decimal("0.0999"),
        price=Decimal("50000"),
        fee_amount=Decimal("0"),
        fee_asset="USDT",
        timestamp=_T0 + timedelta(hours=4),
    )
    p = p.apply_fill(sell, _RULES)
    assert _BTC not in p.positions
    assert p.dust[_BTC].qty == Decimal("0.0001")
    # Conservation at constant mark price 50000: cash + dust == initial 10000
    assert p.compute_equity({_BTC: Decimal("50000")}) == Decimal("10000")


def test_mark_equity_hwm_and_utc_day_rollover() -> None:
    p = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0)
    buy = Fill(
        fill_id="b1",
        client_order_id="cid-1",
        symbol=_BTC,
        side=Side.BUY,
        qty=Decimal("0.1000"),
        price=Decimal("50000"),
        fee_amount=Decimal("0"),
        fee_asset="BTC",
        timestamp=_T0,
    )
    p = p.apply_fill(buy, _RULES, initial_stop_price=Decimal("48000"))
    p = p.mark_equity({_BTC: Decimal("55000")}, as_of_utc=_T0 + timedelta(hours=12))
    assert p.equity_hwm == Decimal("10500")
    assert p.daily_start_equity == Decimal("10000")

    # Next UTC day resets daily_start_equity while preserving HWM
    p = p.mark_equity({_BTC: Decimal("52000")}, as_of_utc=_T0 + timedelta(days=1))
    assert p.equity_hwm == Decimal("10500")
    assert p.daily_start_equity == Decimal("10200")


@given(
    buy_fractions=st.lists(
        st.decimals(min_value=Decimal("0.01"), max_value=Decimal("0.20"), places=4),
        min_size=1,
        max_size=5,
    ),
    sell_fractions=st.lists(
        st.decimals(min_value=Decimal("0.10"), max_value=Decimal("0.80"), places=4),
        min_size=1,
        max_size=4,
    ),
)
def test_conservation_at_constant_price_with_fees(
    buy_fractions: list[Decimal],
    sell_fractions: list[Decimal],
) -> None:
    price = Decimal("50000")
    initial_cash = Decimal("100000")
    p = PortfolioState.initial(initial_cash, as_of_utc=_T0)
    fee_rate = Decimal("0.001")

    for idx, frac in enumerate(buy_fractions):
        qty = (frac * Decimal("0.2")).quantize(Decimal("0.0001"))
        if qty < _RULES.min_amount or qty * price > p.cash_usdt:
            continue
        fee_btc = qty * fee_rate
        p = p.apply_fill(
            Fill(
                fill_id=f"b-{idx}",
                client_order_id=f"cb-{idx}",
                symbol=_BTC,
                side=Side.BUY,
                qty=qty,
                price=price,
                fee_amount=fee_btc,
                fee_asset="BTC",
                timestamp=_T0 + timedelta(minutes=idx + 1),
            ),
            _RULES,
            initial_stop_price=Decimal("45000"),
        )

    for idx, frac in enumerate(sell_fractions):
        pos = p.positions.get(_BTC)
        if pos is None:
            break
        sell_qty = (pos.qty * frac).quantize(Decimal("0.0001"))
        if sell_qty <= Decimal("0") or sell_qty > pos.qty:
            continue
        fee_usdt = sell_qty * price * fee_rate
        p = p.apply_fill(
            Fill(
                fill_id=f"s-{idx}",
                client_order_id=f"cs-{idx}",
                symbol=_BTC,
                side=Side.SELL,
                qty=sell_qty,
                price=price,
                fee_amount=fee_usdt,
                fee_asset="USDT",
                timestamp=_T0 + timedelta(hours=1, minutes=idx + 1),
            ),
            _RULES,
        )

    equity = p.compute_equity({_BTC: price}, include_dust=True)
    assert equity + p.cumulative_fees_quote_equiv == initial_cash


def test_portfolio_edge_cases_and_error_guards() -> None:
    eth = Symbol.parse("ETH/USDT")
    p = PortfolioState.initial(Decimal("1000"), as_of_utc=_T0)

    with pytest.raises(InsufficientBalanceError):
        p.release_cash(Decimal("1"))

    # Buy below min_cost becomes dust directly
    tiny_buy = Fill(
        fill_id="b-tiny",
        client_order_id="c-tiny",
        symbol=_BTC,
        side=Side.BUY,
        qty=Decimal("0.0001"),
        price=Decimal("50000"),
        fee_amount=Decimal("0"),
        fee_asset="BTC",
        timestamp=_T0,
    )
    p_dust = p.apply_fill(tiny_buy, _RULES)
    assert _BTC not in p_dust.positions
    assert p_dust.dust[_BTC].qty == Decimal("0.0001")

    # Buy with fee paid in third-party token (e.g., MNT/BNB) leaves net_base == qty
    buy_ok = Fill(
        fill_id="b-ok",
        client_order_id="c-ok",
        symbol=_BTC,
        side=Side.BUY,
        qty=Decimal("0.0100"),
        price=Decimal("50000"),
        fee_amount=Decimal("1"),
        fee_asset="MNT",
        timestamp=_T0,
    )
    p_open = p.apply_fill(buy_ok, _RULES, initial_stop_price=Decimal("45000"))
    assert p_open.positions[_BTC].qty == Decimal("0.0100")
    assert p_open.cumulative_fees_quote_equiv == Decimal("0")

    # Missing mark price for open position raises
    with pytest.raises(Exception, match="mark price"):
        p_open.compute_equity({eth: Decimal("3000")})

    # Oversized sell or symbol mismatch raises
    with pytest.raises(InsufficientBalanceError):
        p_open.apply_fill(
            Fill(
                fill_id="s-big",
                client_order_id="c-big",
                symbol=_BTC,
                side=Side.SELL,
                qty=Decimal("0.0200"),
                price=Decimal("50000"),
                fee_amount=Decimal("0"),
                fee_asset="USDT",
                timestamp=_T0,
            ),
            _RULES,
        )

    with pytest.raises(Exception, match="MarketRules"):
        p_open.apply_fill(
            Fill(
                fill_id="s-sym",
                client_order_id="c-sym",
                symbol=eth,
                side=Side.SELL,
                qty=Decimal("0.1"),
                price=Decimal("3000"),
                fee_amount=Decimal("0"),
                fee_asset="USDT",
                timestamp=_T0,
            ),
            _RULES,
        )


def test_portfolio_model_invariants() -> None:
    from bot.domain import DustBalance, InvalidDomainValueError, Position

    for pos_bad in (
        {"qty": Decimal("0")},
        {"avg_entry_price": Decimal("0")},
        {"stop_price": Decimal("-1")},
        {"highest_close": Decimal("0")},
        {"total_cost_quote": Decimal("-1")},
    ):
        pos_args = {
            "symbol": _BTC,
            "qty": Decimal("1"),
            "avg_entry_price": Decimal("100"),
            "stop_price": Decimal("90"),
            "highest_close": Decimal("100"),
            "opened_at": _T0,
            "total_cost_quote": Decimal("100"),
        }
        pos_args.update(pos_bad)
        with pytest.raises(InvalidDomainValueError):
            Position(**pos_args)  # type: ignore[arg-type]

    valid_pos = Position(
        _BTC, Decimal("1"), Decimal("100"), Decimal("90"), Decimal("100"), _T0, Decimal("100")
    )
    with pytest.raises(InvalidDomainValueError):
        valid_pos.with_trailing_stop(Decimal("0"), Decimal("90"))
    with pytest.raises(InvalidDomainValueError):
        valid_pos.with_trailing_stop(Decimal("100"), Decimal("-1"))

    with pytest.raises(InvalidDomainValueError):
        DustBalance(_BTC, "BTC", Decimal("0"), _T0)
    with pytest.raises(InvalidDomainValueError):
        DustBalance(_BTC, " ", Decimal("0.0001"), _T0)

    for pf_bad in (
        {"cash_usdt": Decimal("-1")},
        {"reserved_usdt": Decimal("-1")},
        {"cumulative_fees_quote_equiv": Decimal("-1")},
        {"equity_hwm": Decimal("-1")},
    ):
        with pytest.raises(InvalidDomainValueError):
            PortfolioState(**{"cash_usdt": Decimal("100"), **pf_bad})  # type: ignore[arg-type]

    with pytest.raises(InvalidDomainValueError):
        PortfolioState.initial(Decimal("-1"), as_of_utc=_T0)
    p = PortfolioState.initial(Decimal("100"), as_of_utc=_T0)
    with pytest.raises(InvalidDomainValueError):
        p.reserve_cash(Decimal("0"))
    with pytest.raises(InvalidDomainValueError):
        p.release_cash(Decimal("0"))
