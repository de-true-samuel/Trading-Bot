from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hypothesis import given
from hypothesis import strategies as st

from bot.config import RiskConfig
from bot.data import OrderBookSnapshot
from bot.domain import (
    Fill,
    MarketRules,
    PortfolioState,
    Side,
    Symbol,
    is_multiple_of_step,
)
from bot.risk import RiskManager
from bot.strategy import ExitReason, SignalAction, TradeSignal

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")
_ETH = Symbol.parse("ETH/USDT")
_BTC_RULES = MarketRules(
    symbol=_BTC,
    step_size=Decimal("0.0001"),
    tick_size=Decimal("0.1"),
    min_amount=Decimal("0.0001"),
    min_cost=Decimal("10"),
)


def _entry_signal(
    symbol: Symbol = _BTC,
    close: str = "50000",
    atr14: str = "1000",
) -> TradeSignal:
    return TradeSignal(
        symbol=symbol,
        action=SignalAction.ENTER,
        bar_ts=_T0,
        bar_close=Decimal(close),
        atr14=Decimal(atr14),
        priority_score=Decimal("1.5"),
    )


def test_atr_sizing_and_notional_caps() -> None:
    rm = RiskManager(RiskConfig())
    p = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0)
    marks = {_BTC: Decimal("50000"), _ETH: Decimal("3000")}

    # risk_budget = 100, stop_distance = 2.5 * 1000 = 2500 -> raw_qty = 0.04 BTC
    dec = rm.size_entry(_entry_signal(close="50000", atr14="1000"), p, _BTC_RULES, marks)
    assert dec.approved is True
    assert dec.proposal is not None
    assert dec.proposal.qty == Decimal("0.0400")
    assert dec.proposal.initial_stop_price == Decimal("47500")

    # Extremely low ATR (10) -> raw_qty = 4 BTC, capped at 50% equity (0.1 BTC)
    dec_capped = rm.size_entry(_entry_signal(close="50000", atr14="10"), p, _BTC_RULES, marks)
    assert dec_capped.approved is True
    assert dec_capped.proposal is not None
    assert dec_capped.proposal.qty == Decimal("0.1000")


def test_cash_buffer_and_concurrent_position_caps() -> None:
    cfg = RiskConfig(max_concurrent_positions=1)
    rm = RiskManager(cfg)
    p = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0).apply_fill(
        Fill("b1", "c1", _ETH, Side.BUY, Decimal("1"), Decimal("3000"), Decimal("0"), "ETH", _T0),
        MarketRules(_ETH, Decimal("0.001"), Decimal("0.01"), Decimal("0.001"), Decimal("5")),
        initial_stop_price=Decimal("2700"),
    )
    marks = {_BTC: Decimal("50000"), _ETH: Decimal("3000")}
    dec = rm.size_entry(_entry_signal(), p, _BTC_RULES, marks)
    assert dec.approved is False
    assert dec.rejection_reason is not None
    assert "max_concurrent_positions" in dec.rejection_reason

    # With 2 positions allowed & 5000 reserved: cash_budget = 7000 - 5000 - 500 = 1500
    rm2 = RiskManager(RiskConfig())
    dec2 = rm2.size_entry(
        _entry_signal(close="50000", atr14="10"),
        p,
        _BTC_RULES,
        marks,
        reserved_additional_usdt=Decimal("5000"),
    )
    assert dec2.approved is True
    assert dec2.proposal is not None
    assert dec2.proposal.notional_usdt <= Decimal("1500")


def test_liquidity_guard_and_trailing_stop_and_exit_sizing() -> None:
    rm = RiskManager(RiskConfig())
    p = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0)
    marks = {_BTC: Decimal("50000")}

    wide_book = OrderBookSnapshot(_BTC, Decimal("49800"), Decimal("50100"), _T0)
    dec_wide = rm.size_entry(_entry_signal(), p, _BTC_RULES, marks, book=wide_book)
    assert dec_wide.approved is False
    assert dec_wide.rejection_reason is not None
    assert "spread" in dec_wide.rejection_reason

    deviated_book = OrderBookSnapshot(_BTC, Decimal("51000"), Decimal("51010"), _T0)
    dec_dev = rm.size_entry(_entry_signal(), p, _BTC_RULES, marks, book=deviated_book)
    assert dec_dev.approved is False
    assert dec_dev.rejection_reason is not None
    assert "deviation" in dec_dev.rejection_reason

    good_book = OrderBookSnapshot(_BTC, Decimal("50000"), Decimal("50020"), _T0)
    dec_ok = rm.size_entry(_entry_signal(), p, _BTC_RULES, marks, book=good_book)
    assert dec_ok.approved is True
    assert dec_ok.proposal is not None
    assert dec_ok.proposal.reference_price == Decimal("50020.0")

    # Trailing stop
    p_open = p.apply_fill(
        Fill(
            "b1", "c1", _BTC, Side.BUY, Decimal("0.1"), Decimal("50000"), Decimal("0"), "BTC", _T0
        ),
        _BTC_RULES,
        initial_stop_price=Decimal("47500"),
    )
    pos = rm.update_trailing_stop(p_open.positions[_BTC], Decimal("53000"), Decimal("1000"))
    assert pos.highest_close == Decimal("53000")
    assert pos.stop_price == Decimal("50000")  # 53000 - 3*1000
    pos_pullback = rm.update_trailing_stop(pos, Decimal("51000"), Decimal("1200"))
    assert pos_pullback.stop_price == Decimal("50000")  # monotonic

    exit_sig = TradeSignal(
        symbol=_BTC,
        action=SignalAction.EXIT,
        bar_ts=_T0 + timedelta(hours=4),
        bar_close=Decimal("49900"),
        atr14=Decimal("1000"),
        exit_reason=ExitReason.TRAILING_STOP,
    )
    exit_dec = rm.size_exit(exit_sig, pos_pullback, _BTC_RULES)
    assert exit_dec.approved is True
    assert exit_dec.proposal is not None
    assert exit_dec.proposal.side is Side.SELL
    assert exit_dec.proposal.qty == Decimal("0.1000")
    assert exit_dec.proposal.exit_reason is ExitReason.TRAILING_STOP


def test_circuit_breakers_daily_drawdown_and_rejections() -> None:
    rm = RiskManager(RiskConfig())
    p = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0).apply_fill(
        Fill(
            "b1", "c1", _BTC, Side.BUY, Decimal("0.2"), Decimal("50000"), Decimal("0"), "BTC", _T0
        ),
        _BTC_RULES,
        initial_stop_price=Decimal("40000"),
    )

    # -2.9% daily drop: allowed
    cb_ok = rm.evaluate_circuit_breakers(
        p, {_BTC: Decimal("48550")}, as_of_utc=_T0 + timedelta(hours=4)
    )
    assert cb_ok.entries_allowed is True

    # -3.0% daily drop: daily pause
    cb_daily = rm.evaluate_circuit_breakers(
        p, {_BTC: Decimal("48500")}, as_of_utc=_T0 + timedelta(hours=4)
    )
    assert cb_daily.daily_entries_paused is True
    assert cb_daily.kill_switch_triggered is False
    assert cb_daily.entries_allowed is False

    # -15.0% drawdown from HWM: kill switch
    cb_kill = rm.evaluate_circuit_breakers(
        p, {_BTC: Decimal("42500")}, as_of_utc=_T0 + timedelta(days=2)
    )
    assert cb_kill.kill_switch_triggered is True
    assert cb_kill.entries_allowed is False

    # 5 consecutive rejections: halt
    cb_rej = rm.evaluate_circuit_breakers(
        p, {_BTC: Decimal("50000")}, as_of_utc=_T0 + timedelta(hours=4), consecutive_rejections=5
    )
    assert cb_rej.entries_allowed is False
    assert cb_rej.halted_reason is not None
    assert "consecutive" in cb_rej.halted_reason

    # Entry rejected when circuit breaker active
    dec = rm.size_entry(
        _entry_signal(symbol=_ETH),
        p,
        MarketRules(_ETH, Decimal("0.001"), Decimal("0.01"), Decimal("0.001"), Decimal("5")),
        {_BTC: Decimal("48500"), _ETH: Decimal("3000")},
        circuit_state=cb_daily,
    )
    assert dec.approved is False

    # Additional risk guard rejections: wrong signal action, already open, atr<=0, bar_close<=0
    assert (
        rm.check_liquidity_guard(
            Decimal("0"), OrderBookSnapshot(_BTC, Decimal("10"), Decimal("10.01"), _T0)
        )[0]
        is False
    )
    assert (
        rm.size_entry(
            TradeSignal(_BTC, SignalAction.EXIT, _T0, Decimal("50000"), Decimal("1000")),
            p,
            _BTC_RULES,
            {_BTC: Decimal("50000")},
        ).approved
        is False
    )
    assert (
        rm.size_entry(_entry_signal(symbol=_BTC), p, _BTC_RULES, {_BTC: Decimal("50000")}).approved
        is False
    )
    p_flat = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0)
    assert (
        rm.size_entry(
            _entry_signal(atr14="0"), p_flat, _BTC_RULES, {_BTC: Decimal("50000")}
        ).approved
        is False
    )
    assert (
        rm.size_entry(
            _entry_signal(close="0.01"), p_flat, _BTC_RULES, {_BTC: Decimal("0.01")}
        ).approved
        is False
    )
    assert rm.size_exit(_entry_signal(), p.positions[_BTC], _BTC_RULES).approved is False
    assert (
        rm.size_exit(
            TradeSignal(_BTC, SignalAction.EXIT, _T0, Decimal("0"), Decimal("1000")),
            p.positions[_BTC],
            _BTC_RULES,
        ).approved
        is False
    )


@given(
    equity=st.decimals(min_value=Decimal("500"), max_value=Decimal("1000000"), places=2),
    price=st.decimals(min_value=Decimal("100"), max_value=Decimal("100000"), places=2),
    atr_val=st.decimals(min_value=Decimal("1"), max_value=Decimal("5000"), places=2),
)
def test_size_entry_invariants(equity: Decimal, price: Decimal, atr_val: Decimal) -> None:
    rm = RiskManager(RiskConfig())
    p = PortfolioState.initial(equity, as_of_utc=_T0)
    sig = TradeSignal(
        symbol=_BTC,
        action=SignalAction.ENTER,
        bar_ts=_T0,
        bar_close=price,
        atr14=atr_val,
        priority_score=Decimal("1"),
    )
    dec = rm.size_entry(sig, p, _BTC_RULES, {_BTC: price})
    if dec.approved:
        assert dec.proposal is not None
        assert is_multiple_of_step(dec.proposal.qty, _BTC_RULES.step_size)
        assert dec.proposal.notional_usdt <= equity * Decimal("0.50")
        assert dec.proposal.notional_usdt <= p.cash_usdt - (equity * Decimal("0.05"))
