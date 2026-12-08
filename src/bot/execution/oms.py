"""Idempotent Order Management System (OMS) with write-ahead persistence and TTL polling."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import structlog

from bot.config import ExecutionConfig
from bot.data import OrderBookSnapshot
from bot.domain import (
    MarketRules,
    Order,
    OrderStatus,
    OrderType,
    PortfolioState,
    Side,
    Symbol,
    TimeInForce,
    ensure_utc,
    make_client_order_id,
    quantize_price,
    quantize_qty,
    validate_order_filters,
)
from bot.execution.ports import (
    ExchangeOrderResult,
    ExchangePort,
    ExchangeRejectedError,
    ExchangeTimeoutError,
    ExchangeTransientError,
)
from bot.risk import OrderProposal
from bot.storage import SqliteStateRepository

_ZERO = Decimal("0")
_ONE = Decimal("1")
_TEN_THOUSAND = Decimal("10000")

FLAG_CONSECUTIVE_REJECTIONS = "consecutive_rejections"
FLAG_RECONCILIATION_HALTED = "reconciliation_halted"
FLAG_KILL_SWITCH_ACTIVE = "kill_switch_active"

_logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ExecutionOutcome:
    """Result of executing a single RiskManager OrderProposal."""

    order: Order
    portfolio: PortfolioState
    submitted: bool
    rejected: bool
    needs_reconcile: bool
    implementation_shortfall_bps: Decimal | None
    message: str | None = None


def compute_marketable_limit_price(
    book: OrderBookSnapshot,
    side: Side,
    collar_pct: Decimal,
    rules: MarketRules,
) -> Decimal:
    """Compute a tick-quantized marketable limit price using top-of-book + collar."""
    if side is Side.BUY:
        raw = book.best_ask * (_ONE + collar_pct)
    else:
        raw = book.best_bid * (_ONE - collar_pct)
    quantized = quantize_price(raw, rules, side)
    return max(rules.tick_size, quantized)


def compute_implementation_shortfall_bps(
    *,
    side: Side,
    reference_price: Decimal,
    avg_fill_price: Decimal | None,
) -> Decimal | None:
    """Return realized execution slippage vs reference_price in bps (positive = cost)."""
    if avg_fill_price is None or reference_price <= _ZERO:
        return None
    if side is Side.BUY:
        return ((avg_fill_price - reference_price) / reference_price) * _TEN_THOUSAND
    return ((reference_price - avg_fill_price) / reference_price) * _TEN_THOUSAND


def compute_hard_stop_prices(
    *,
    entry_price: Decimal,
    initial_stop_price: Decimal,
    rules: MarketRules,
    risk_mult: Decimal = Decimal("2.0"),
    collar_pct: Decimal = Decimal("0.01"),
) -> tuple[Decimal, Decimal]:
    """Compute tick-quantized (trigger_price, limit_price) for an exchange protective stop."""
    risk_dist = max(_ZERO, entry_price - initial_stop_price)
    if risk_dist == _ZERO:
        risk_dist = entry_price * Decimal("0.05")
    trigger_raw = max(rules.tick_size, entry_price - (risk_mult * risk_dist))
    trigger_px = max(rules.tick_size, quantize_price(trigger_raw, rules, Side.SELL))
    limit_px = max(
        rules.tick_size,
        quantize_price(trigger_px * (_ONE - collar_pct), rules, Side.SELL),
    )
    return trigger_px, limit_px


class ExecutionEngine:
    """Drives order lifecycle from CREATED -> terminal state with SQLite write-ahead safety."""

    def __init__(
        self,
        *,
        exchange: ExchangePort,
        repo: SqliteStateRepository,
        exec_config: ExecutionConfig,
        mode: str,
        run_id: str | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._exchange = exchange
        self._repo = repo
        self._config = exec_config
        self._mode = mode
        self._run_id = run_id
        self._sleep = sleep_fn
        self._now_fn = now_fn

    def _now(self, fallback: datetime) -> datetime:
        if self._now_fn is not None:
            return ensure_utc(self._now_fn())
        return ensure_utc(fallback)

    def _increment_rejections(self, now_utc: datetime) -> int:
        raw = self._repo.get_flag(FLAG_CONSECUTIVE_REJECTIONS)
        count = (int(raw) if raw is not None else 0) + 1
        self._repo.set_flag(FLAG_CONSECUTIVE_REJECTIONS, str(count), updated_at=now_utc)
        return count

    def _reset_rejections(self, now_utc: datetime) -> None:
        self._repo.set_flag(FLAG_CONSECUTIVE_REJECTIONS, "0", updated_at=now_utc)

    def _apply_exchange_result(
        self,
        *,
        order: Order,
        result: ExchangeOrderResult,
        rules: MarketRules,
        portfolio: PortfolioState,
        initial_stop_price: Decimal,
        stop_exit_cooldown_until: datetime | None,
        now_utc: datetime,
    ) -> tuple[Order, PortfolioState]:
        updated_order = order
        updated_portfolio = portfolio

        fills = list(result.fills)
        if result.filled_qty > updated_order.filled_qty and not fills:
            fills = self._exchange.fetch_fills_for_order(
                exchange_order_id=result.exchange_order_id or updated_order.exchange_order_id,
                client_order_id=updated_order.client_order_id,
                symbol=updated_order.symbol,
            )

        for fill in fills:
            if fill.fill_id in updated_order.applied_fill_ids:
                continue
            updated_order = updated_order.apply_fill(fill, at=now_utc)
            self._repo.record_fill(fill)
            updated_portfolio = updated_portfolio.apply_fill(
                fill,
                rules,
                initial_stop_price=initial_stop_price,
                stop_exit_cooldown_until=stop_exit_cooldown_until,
            )

        target_status = result.status
        if target_status is not updated_order.status and not updated_order.status.is_terminal:
            updated_order = updated_order.transition(
                target_status,
                at=now_utc,
                exchange_order_id=result.exchange_order_id,
            )
        elif result.exchange_order_id is not None and updated_order.exchange_order_id is None:
            # Attach exchange_order_id without violating status transition table.
            from dataclasses import replace

            updated_order = replace(
                updated_order,
                exchange_order_id=result.exchange_order_id,
                updated_at=now_utc,
            )

        self._repo.upsert_order(updated_order, run_id=self._run_id)
        return updated_order, updated_portfolio

    def execute_proposal(
        self,
        proposal: OrderProposal,
        rules: MarketRules,
        portfolio: PortfolioState,
        *,
        bar_ts: datetime,
        now_utc: datetime,
        book: OrderBookSnapshot | None = None,
        seq: int = 1,
        is_emergency: bool = False,
        stop_exit_cooldown_until: datetime | None = None,
    ) -> ExecutionOutcome:
        """Execute a risk-approved proposal idempotently with TTL cancel and fee accounting."""
        utc_bar = ensure_utc(bar_ts)
        utc_now = ensure_utc(now_utc)
        cid = make_client_order_id(self._mode, proposal.symbol, utc_bar, proposal.side, seq=seq)

        # Idempotency check against persisted SQLite orders
        existing = self._repo.get_order(cid)
        if existing is not None:
            shortfall = compute_implementation_shortfall_bps(
                side=existing.side,
                reference_price=proposal.reference_price,
                avg_fill_price=existing.avg_fill_price,
            )
            return ExecutionOutcome(
                order=existing,
                portfolio=portfolio,
                submitted=False,
                rejected=existing.status is OrderStatus.REJECTED,
                needs_reconcile=existing.status is OrderStatus.UNKNOWN_NEEDS_RECONCILE,
                implementation_shortfall_bps=shortfall,
                message="idempotent hit: order already exists locally",
            )

        collar = (
            self._config.emergency_collar_pct if is_emergency else self._config.limit_collar_pct
        )
        if book is not None:
            limit_price = compute_marketable_limit_price(book, proposal.side, collar, rules)
        else:
            raw_px = (
                proposal.reference_price * (_ONE + collar)
                if proposal.side is Side.BUY
                else proposal.reference_price * (_ONE - collar)
            )
            limit_price = max(rules.tick_size, quantize_price(raw_px, rules, proposal.side))

        reserved_amount = _ZERO
        working_portfolio = portfolio
        if proposal.side is Side.BUY:
            required_reserve = proposal.qty * limit_price
            if required_reserve > working_portfolio.cash_usdt:
                # Try clamping to proposal.reference_price if collar pushed above free cash
                if proposal.qty * proposal.reference_price <= working_portfolio.cash_usdt:
                    limit_price = quantize_price(proposal.reference_price, rules, Side.BUY)
                    required_reserve = proposal.qty * limit_price
                else:
                    created = Order(
                        client_order_id=cid,
                        symbol=proposal.symbol,
                        side=proposal.side,
                        order_type=OrderType.LIMIT,
                        time_in_force=TimeInForce.GTC,
                        qty=proposal.qty,
                        limit_price=limit_price,
                        bar_ts=utc_bar,
                        created_at=utc_now,
                        updated_at=utc_now,
                        status=OrderStatus.CREATED,
                    ).transition(OrderStatus.REJECTED, at=utc_now)
                    self._repo.upsert_order(created, run_id=self._run_id)
                    return ExecutionOutcome(
                        order=created,
                        portfolio=portfolio,
                        submitted=False,
                        rejected=True,
                        needs_reconcile=False,
                        implementation_shortfall_bps=None,
                        message="insufficient free cash to reserve limit notional",
                    )
            reserved_amount = required_reserve
            working_portfolio = working_portfolio.reserve_cash(reserved_amount)

        # Write-ahead intent BEFORE touching the exchange
        order = Order(
            client_order_id=cid,
            symbol=proposal.symbol,
            side=proposal.side,
            order_type=OrderType.LIMIT,
            time_in_force=TimeInForce.GTC,
            qty=proposal.qty,
            limit_price=limit_price,
            bar_ts=utc_bar,
            created_at=utc_now,
            updated_at=utc_now,
            status=OrderStatus.CREATED,
        )
        self._repo.upsert_order(order, run_id=self._run_id)

        order = order.transition(OrderStatus.SUBMITTING, at=utc_now)
        self._repo.upsert_order(order, run_id=self._run_id)

        initial_stop = (
            proposal.initial_stop_price if proposal.initial_stop_price is not None else _ZERO
        )

        try:
            ex_result = self._exchange.create_order(
                client_order_id=cid,
                symbol=proposal.symbol,
                side=proposal.side,
                order_type=OrderType.LIMIT,
                time_in_force=TimeInForce.GTC,
                qty=proposal.qty,
                price=limit_price,
            )
        except ExchangeRejectedError as exc:
            now_rej = self._now(utc_now)
            order = order.transition(OrderStatus.REJECTED, at=now_rej)
            self._repo.upsert_order(order, run_id=self._run_id)
            if reserved_amount > _ZERO and working_portfolio.reserved_usdt >= reserved_amount:
                working_portfolio = working_portfolio.release_cash(reserved_amount)
            rej_count = self._increment_rejections(now_rej)
            _logger.warning(
                "order_rejected",
                client_order_id=cid,
                symbol=proposal.symbol.value,
                consecutive_rejections=rej_count,
                error=str(exc),
            )
            return ExecutionOutcome(
                order=order,
                portfolio=working_portfolio,
                submitted=True,
                rejected=True,
                needs_reconcile=False,
                implementation_shortfall_bps=None,
                message=str(exc),
            )
        except (ExchangeTimeoutError, ExchangeTransientError) as exc:
            now_to = self._now(utc_now)
            order = order.transition(OrderStatus.UNKNOWN_NEEDS_RECONCILE, at=now_to)
            self._repo.upsert_order(order, run_id=self._run_id)
            _logger.error(
                "order_submit_ambiguous",
                client_order_id=cid,
                symbol=proposal.symbol.value,
                error=str(exc),
            )
            fetched: ExchangeOrderResult | None = None
            try:
                fetched = self._exchange.fetch_order_by_client_id(cid, proposal.symbol)
            except (ExchangeTimeoutError, ExchangeTransientError):
                fetched = None

            if fetched is None:
                self._repo.set_flag(FLAG_RECONCILIATION_HALTED, "true", updated_at=now_to)
                return ExecutionOutcome(
                    order=order,
                    portfolio=working_portfolio,
                    submitted=True,
                    rejected=False,
                    needs_reconcile=True,
                    implementation_shortfall_bps=None,
                    message=f"ambiguous submit timeout: {exc}",
                )
            ex_result = fetched

        self._reset_rejections(self._now(utc_now))
        pre_reserved = working_portfolio.reserved_usdt
        order, working_portfolio = self._apply_exchange_result(
            order=order,
            result=ex_result,
            rules=rules,
            portfolio=working_portfolio,
            initial_stop_price=initial_stop,
            stop_exit_cooldown_until=stop_exit_cooldown_until,
            now_utc=self._now(utc_now),
        )

        # Poll up to TTL if still open / partially filled
        max_polls = max(
            1,
            self._config.order_ttl_seconds // self._config.order_poll_interval_seconds,
        )
        poll_idx = 0
        while not order.status.is_terminal and poll_idx < max_polls:
            self._sleep(float(self._config.order_poll_interval_seconds))
            poll_idx += 1
            try:
                polled = self._exchange.fetch_order_by_client_id(cid, proposal.symbol)
            except (ExchangeTimeoutError, ExchangeTransientError) as exc:
                _logger.warning(
                    "order_poll_transient_error",
                    client_order_id=cid,
                    attempt=poll_idx,
                    error=str(exc),
                )
                continue
            if polled is None:
                continue
            order, working_portfolio = self._apply_exchange_result(
                order=order,
                result=polled,
                rules=rules,
                portfolio=working_portfolio,
                initial_stop_price=initial_stop,
                stop_exit_cooldown_until=stop_exit_cooldown_until,
                now_utc=self._now(utc_now),
            )

        # Cancel residual on TTL expiry if not terminal
        if not order.status.is_terminal:
            try:
                canceled_res = self._exchange.cancel_order(
                    exchange_order_id=order.exchange_order_id,
                    client_order_id=cid,
                    symbol=proposal.symbol,
                )
                order, working_portfolio = self._apply_exchange_result(
                    order=order,
                    result=canceled_res,
                    rules=rules,
                    portfolio=working_portfolio,
                    initial_stop_price=initial_stop,
                    stop_exit_cooldown_until=stop_exit_cooldown_until,
                    now_utc=self._now(utc_now),
                )
            except (ExchangeTimeoutError, ExchangeTransientError) as exc:
                now_cxl = self._now(utc_now)
                order = order.transition(OrderStatus.UNKNOWN_NEEDS_RECONCILE, at=now_cxl)
                self._repo.upsert_order(order, run_id=self._run_id)
                self._repo.set_flag(FLAG_RECONCILIATION_HALTED, "true", updated_at=now_cxl)
                return ExecutionOutcome(
                    order=order,
                    portfolio=working_portfolio,
                    submitted=True,
                    rejected=False,
                    needs_reconcile=True,
                    implementation_shortfall_bps=compute_implementation_shortfall_bps(
                        side=order.side,
                        reference_price=proposal.reference_price,
                        avg_fill_price=order.avg_fill_price,
                    ),
                    message=f"cancel failed after TTL: {exc}",
                )

        # Release any leftover reserved cash once terminal on BUY
        if proposal.side is Side.BUY and order.status.is_terminal and reserved_amount > _ZERO:
            spent_from_reserved = pre_reserved - working_portfolio.reserved_usdt
            unspent = max(_ZERO, reserved_amount - spent_from_reserved)
            releasable = min(working_portfolio.reserved_usdt, unspent)
            if releasable > _ZERO:
                working_portfolio = working_portfolio.release_cash(releasable)

        shortfall = compute_implementation_shortfall_bps(
            side=order.side,
            reference_price=proposal.reference_price,
            avg_fill_price=order.avg_fill_price,
        )
        _logger.info(
            "order_execution_finished",
            client_order_id=cid,
            symbol=proposal.symbol.value,
            side=proposal.side.value,
            status=order.status.value,
            filled_qty=str(order.filled_qty),
            avg_fill_price=str(order.avg_fill_price) if order.avg_fill_price is not None else None,
            implementation_shortfall_bps=str(round(shortfall, 2))
            if shortfall is not None
            else None,
        )
        return ExecutionOutcome(
            order=order,
            portfolio=working_portfolio,
            submitted=True,
            rejected=order.status is OrderStatus.REJECTED,
            needs_reconcile=order.status is OrderStatus.UNKNOWN_NEEDS_RECONCILE,
            implementation_shortfall_bps=shortfall,
        )

    def place_protective_stop(
        self,
        *,
        symbol: Symbol,
        qty: Decimal,
        trigger_price: Decimal,
        limit_price: Decimal,
        rules: MarketRules,
        bar_ts: datetime,
        now_utc: datetime,
        seq: int = 90,
    ) -> Order | None:
        """Place a resting exchange-resident STOP_LIMIT sell order for downtime protection."""
        utc_bar = ensure_utc(bar_ts)
        utc_now = ensure_utc(now_utc)
        q_qty = quantize_qty(qty, rules)
        q_trig = max(rules.tick_size, quantize_price(trigger_price, rules, Side.SELL))
        q_lim = max(rules.tick_size, quantize_price(limit_price, rules, Side.SELL))
        chk = validate_order_filters(q_qty, q_lim, rules, cost_safety_mult=_ONE)
        if not chk.valid:
            _logger.info("protective_stop_skipped", symbol=symbol.value, reason=chk.reason)
            return None

        cid = make_client_order_id(self._mode, symbol, utc_bar, Side.SELL, seq=seq)
        existing = self._repo.get_order(cid)
        if existing is not None:
            return existing

        order = Order(
            client_order_id=cid,
            symbol=symbol,
            side=Side.SELL,
            order_type=OrderType.STOP_LIMIT,
            time_in_force=TimeInForce.GTC,
            qty=q_qty,
            limit_price=q_lim,
            stop_price=q_trig,
            bar_ts=utc_bar,
            created_at=utc_now,
            updated_at=utc_now,
            status=OrderStatus.CREATED,
        )
        self._repo.upsert_order(order, run_id=self._run_id)
        order = order.transition(OrderStatus.SUBMITTING, at=utc_now)
        self._repo.upsert_order(order, run_id=self._run_id)

        try:
            res = self._exchange.create_order(
                client_order_id=cid,
                symbol=symbol,
                side=Side.SELL,
                order_type=OrderType.STOP_LIMIT,
                time_in_force=TimeInForce.GTC,
                qty=q_qty,
                price=q_lim,
                stop_price=q_trig,
            )
        except ExchangeRejectedError as exc:
            order = order.transition(OrderStatus.REJECTED, at=self._now(utc_now))
            self._repo.upsert_order(order, run_id=self._run_id)
            _logger.warning("protective_stop_rejected", symbol=symbol.value, error=str(exc))
            return order
        except (ExchangeTimeoutError, ExchangeTransientError) as exc:
            now_to = self._now(utc_now)
            order = order.transition(OrderStatus.UNKNOWN_NEEDS_RECONCILE, at=now_to)
            self._repo.upsert_order(order, run_id=self._run_id)
            self._repo.set_flag(FLAG_RECONCILIATION_HALTED, "true", updated_at=now_to)
            _logger.error("protective_stop_timeout", symbol=symbol.value, error=str(exc))
            return order

        order = order.transition(
            res.status,
            at=self._now(utc_now),
            exchange_order_id=res.exchange_order_id,
        )
        self._repo.upsert_order(order, run_id=self._run_id)
        return order

    def cancel_protective_stops(
        self,
        symbol: Symbol,
        *,
        portfolio: PortfolioState,
        rules: MarketRules,
        now_utc: datetime,
    ) -> PortfolioState:
        """Cancel active STOP_LIMIT orders for symbol and apply any fills executed prior."""
        utc_now = ensure_utc(now_utc)
        working_portfolio = portfolio
        for ord_rec in self._repo.list_active_orders():
            if ord_rec.symbol != symbol or ord_rec.order_type is not OrderType.STOP_LIMIT:
                continue
            try:
                res = self._exchange.cancel_order(
                    exchange_order_id=ord_rec.exchange_order_id,
                    client_order_id=ord_rec.client_order_id,
                    symbol=symbol,
                )
            except (ExchangeTimeoutError, ExchangeTransientError) as exc:
                updated = ord_rec.transition(OrderStatus.UNKNOWN_NEEDS_RECONCILE, at=utc_now)
                self._repo.upsert_order(updated, run_id=self._run_id)
                self._repo.set_flag(FLAG_RECONCILIATION_HALTED, "true", updated_at=utc_now)
                _logger.error(
                    "protective_stop_cancel_failed",
                    client_order_id=ord_rec.client_order_id,
                    error=str(exc),
                )
                continue

            _, working_portfolio = self._apply_exchange_result(
                order=ord_rec,
                result=res,
                rules=rules,
                portfolio=working_portfolio,
                initial_stop_price=_ZERO,
                stop_exit_cooldown_until=None,
                now_utc=utc_now,
            )
        return working_portfolio
