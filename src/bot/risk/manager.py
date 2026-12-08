"""ATR volatility position sizing, exposure caps, Chandelier stops, and circuit breakers."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal

from bot.config import RiskConfig
from bot.data import OrderBookSnapshot
from bot.domain import (
    MarketRules,
    PortfolioState,
    Position,
    Side,
    Symbol,
    ensure_finite_decimal,
    ensure_utc,
    quantize_price,
    quantize_qty,
    validate_order_filters,
)
from bot.risk.models import CircuitBreakerState, OrderProposal, RiskDecision
from bot.strategy import SignalAction, TradeSignal

_ZERO = Decimal("0")
_ONE = Decimal("1")


class RiskManager:
    """Enforces deterministic position sizing, trailing stops, and account circuit breakers."""

    def __init__(self, config: RiskConfig) -> None:
        self._config = config

    def evaluate_circuit_breakers(
        self,
        portfolio: PortfolioState,
        mark_prices: Mapping[Symbol, Decimal],
        *,
        as_of_utc: datetime,
        consecutive_rejections: int = 0,
    ) -> CircuitBreakerState:
        """Evaluate daily loss limit, max rolling drawdown kill-switch, and rejection count."""
        utc_dt = ensure_utc(as_of_utc)
        equity = portfolio.compute_equity(mark_prices)

        dd_pct = (
            (portfolio.equity_hwm - equity) / portfolio.equity_hwm
            if portfolio.equity_hwm > _ZERO
            else _ZERO
        )
        kill_switch = dd_pct >= self._config.max_drawdown_pct

        daily_paused = False
        if portfolio.daily_start_date == utc_dt.date() and portfolio.daily_start_equity > _ZERO:
            daily_loss_pct = (portfolio.daily_start_equity - equity) / portfolio.daily_start_equity
            daily_paused = daily_loss_pct >= self._config.daily_loss_limit_pct

        halted_reason: str | None = None
        if kill_switch:
            halted_reason = (
                f"max drawdown kill-switch triggered: dd={dd_pct:.4f} >= "
                f"{self._config.max_drawdown_pct}"
            )
        elif consecutive_rejections >= self._config.max_consecutive_rejections:
            halted_reason = (
                f"consecutive rejections halt: {consecutive_rejections} >= "
                f"{self._config.max_consecutive_rejections}"
            )
        elif daily_paused:
            halted_reason = f"daily loss limit reached ({self._config.daily_loss_limit_pct})"

        return CircuitBreakerState(
            daily_entries_paused=daily_paused,
            kill_switch_triggered=kill_switch,
            consecutive_rejections=consecutive_rejections,
            halted_reason=halted_reason,
        )

    def update_trailing_stop(
        self,
        position: Position,
        bar_close: Decimal,
        atr14: Decimal,
    ) -> Position:
        """Advance Chandelier trailing stop monotonically on closed bar."""
        close_val = ensure_finite_decimal(bar_close, "bar_close")
        atr_val = ensure_finite_decimal(atr14, "atr14")
        new_highest = max(position.highest_close, close_val)
        candidate = max(_ZERO, new_highest - (self._config.atr_trailing_stop_mult * atr_val))
        return position.with_trailing_stop(close_val, candidate)

    def check_liquidity_guard(
        self,
        bar_close: Decimal,
        book: OrderBookSnapshot,
    ) -> tuple[bool, str | None]:
        """Verify live top-of-book spread and deviation from signal bar_close."""
        close_val = ensure_finite_decimal(bar_close, "bar_close")
        if close_val <= _ZERO:
            return False, "bar_close must be > 0"
        if book.spread_pct > self._config.max_spread_pct:
            return (
                False,
                f"spread {book.spread_pct:.6f} > max_spread_pct {self._config.max_spread_pct}",
            )
        deviation = abs(book.mid_price - close_val) / close_val
        if deviation > self._config.max_price_deviation_pct:
            return (
                False,
                f"price deviation {deviation:.6f} > max {self._config.max_price_deviation_pct}",
            )
        return True, None

    def size_entry(
        self,
        signal: TradeSignal,
        portfolio: PortfolioState,
        rules: MarketRules,
        mark_prices: Mapping[Symbol, Decimal],
        *,
        book: OrderBookSnapshot | None = None,
        circuit_state: CircuitBreakerState | None = None,
        reserved_additional_usdt: Decimal = _ZERO,
    ) -> RiskDecision:
        """Size, cap, quantize, and validate a new long spot entry proposal."""
        if signal.action is not SignalAction.ENTER:
            return RiskDecision(
                approved=False,
                proposal=None,
                rejection_reason=f"size_entry requires ENTER signal; got {signal.action}",
            )
        if circuit_state is not None and not circuit_state.entries_allowed:
            return RiskDecision(
                approved=False,
                proposal=None,
                rejection_reason=circuit_state.halted_reason or "entries paused by circuit breaker",
            )
        if signal.symbol in portfolio.positions:
            return RiskDecision(
                approved=False,
                proposal=None,
                rejection_reason=f"position already open for {signal.symbol}",
            )
        if len(portfolio.positions) >= self._config.max_concurrent_positions:
            return RiskDecision(
                approved=False,
                proposal=None,
                rejection_reason=(
                    f"max_concurrent_positions ({self._config.max_concurrent_positions}) reached"
                ),
            )
        if signal.atr14 <= _ZERO:
            return RiskDecision(
                approved=False,
                proposal=None,
                rejection_reason=f"atr14 must be > 0; got {signal.atr14}",
            )

        if book is not None:
            liq_ok, liq_reason = self.check_liquidity_guard(signal.bar_close, book)
            if not liq_ok:
                return RiskDecision(approved=False, proposal=None, rejection_reason=liq_reason)
            ref_price = book.best_ask
        else:
            ref_price = signal.bar_close

        quant_price = quantize_price(ref_price, rules, Side.BUY)
        if quant_price <= _ZERO:
            return RiskDecision(
                approved=False,
                proposal=None,
                rejection_reason="quantized reference price <= 0",
            )

        equity = portfolio.compute_equity(mark_prices)
        stop_distance = self._config.atr_initial_stop_mult * signal.atr14
        risk_budget = equity * self._config.risk_per_trade_pct
        raw_qty = risk_budget / stop_distance
        initial_stop = max(_ZERO, signal.bar_close - stop_distance)

        max_pos_notional = equity * self._config.max_position_notional_pct
        currently_deployed = (
            sum(
                (pos.qty * mark_prices[sym] for sym, pos in portfolio.positions.items()),
                start=_ZERO,
            )
            + reserved_additional_usdt
        )
        max_deploy_budget = max(
            _ZERO,
            (equity * self._config.max_total_deployed_pct) - currently_deployed,
        )
        free_cash = max(_ZERO, portfolio.cash_usdt - reserved_additional_usdt)
        min_buffer = equity * self._config.min_cash_buffer_pct
        cash_budget = max(_ZERO, free_cash - min_buffer)
        allowed_notional = min(max_pos_notional, max_deploy_budget, cash_budget)

        capped_qty = min(raw_qty, allowed_notional / quant_price)
        quant_qty = quantize_qty(capped_qty, rules)
        filter_res = validate_order_filters(
            quant_qty,
            quant_price,
            rules,
            cost_safety_mult=self._config.min_cost_safety_mult,
        )
        if not filter_res.valid:
            return RiskDecision(
                approved=False,
                proposal=None,
                rejection_reason=filter_res.reason,
            )

        return RiskDecision(
            approved=True,
            proposal=OrderProposal(
                symbol=signal.symbol,
                side=Side.BUY,
                qty=filter_res.qty,
                reference_price=filter_res.price,
                notional_usdt=filter_res.notional,
                initial_stop_price=initial_stop,
            ),
            rejection_reason=None,
        )

    def size_exit(
        self,
        signal: TradeSignal,
        position: Position,
        rules: MarketRules,
        *,
        reference_price: Decimal | None = None,
    ) -> RiskDecision:
        """Quantize and validate a full spot position exit proposal."""
        if signal.action is not SignalAction.EXIT:
            return RiskDecision(
                approved=False,
                proposal=None,
                rejection_reason=f"size_exit requires EXIT signal; got {signal.action}",
            )
        ref_price = reference_price if reference_price is not None else signal.bar_close
        quant_price = quantize_price(ref_price, rules, Side.SELL)
        quant_qty = quantize_qty(position.qty, rules)
        filter_res = validate_order_filters(
            quant_qty,
            quant_price,
            rules,
            cost_safety_mult=_ONE,
        )
        if not filter_res.valid:
            return RiskDecision(
                approved=False,
                proposal=None,
                rejection_reason=filter_res.reason,
            )
        return RiskDecision(
            approved=True,
            proposal=OrderProposal(
                symbol=signal.symbol,
                side=Side.SELL,
                qty=filter_res.qty,
                reference_price=filter_res.price,
                notional_usdt=filter_res.notional,
                exit_reason=signal.exit_reason,
            ),
            rejection_reason=None,
        )
