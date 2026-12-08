"""Startup and periodic reconciliation between local SQLite state and live exchange."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import structlog

from bot.domain import MarketRules, Order, PortfolioState, Symbol, ensure_utc
from bot.execution.oms import FLAG_RECONCILIATION_HALTED
from bot.execution.ports import ExchangePort
from bot.storage import SqliteStateRepository

_ZERO = Decimal("0")
_logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    """Summary of reconciling active orders, open exchange orders, and wallet balances."""

    clean: bool
    reconciled_orders: tuple[Order, ...]
    mismatches: tuple[str, ...]
    portfolio: PortfolioState


def reconcile_state(
    *,
    exchange: ExchangePort,
    repo: SqliteStateRepository,
    portfolio: PortfolioState,
    rules_by_symbol: Mapping[Symbol, MarketRules],
    quote_currency: str = "USDT",
    now_utc: datetime,
    quote_tolerance_usdt: Decimal = Decimal("1.0"),
    run_id: str | None = None,
) -> ReconciliationReport:
    """Reconcile pending local orders and wallet balances against exchange state."""
    utc_now = ensure_utc(now_utc)
    mismatches: list[str] = []
    reconciled_orders: list[Order] = []
    working_portfolio = portfolio

    # 1. Resolve all locally active/unknown orders against the exchange
    active_orders = repo.list_active_orders()
    for local_order in active_orders:
        ex_res = exchange.fetch_order_by_client_id(
            local_order.client_order_id,
            local_order.symbol,
        )
        if ex_res is None:
            mismatches.append(
                f"ACTIVE_ORDER_MISSING_ON_EXCHANGE: {local_order.client_order_id} "
                f"({local_order.status.value})"
            )
            continue

        rules = rules_by_symbol.get(local_order.symbol)
        if rules is None:
            mismatches.append(f"MISSING_MARKET_RULES: {local_order.symbol}")
            continue

        fills = list(ex_res.fills)
        if ex_res.filled_qty > local_order.filled_qty and not fills:
            fills = exchange.fetch_fills_for_order(
                exchange_order_id=ex_res.exchange_order_id or local_order.exchange_order_id,
                client_order_id=local_order.client_order_id,
                symbol=local_order.symbol,
            )

        updated = local_order
        for fill in fills:
            if fill.fill_id in updated.applied_fill_ids:
                continue
            updated = updated.apply_fill(fill, at=utc_now)
            repo.record_fill(fill)
            working_portfolio = working_portfolio.apply_fill(fill, rules)

        if ex_res.status is not updated.status and not updated.status.is_terminal:
            updated = updated.transition(
                ex_res.status,
                at=utc_now,
                exchange_order_id=ex_res.exchange_order_id,
            )

        # Release any reserved cash when a reconciled buy becomes terminal
        if (
            updated.side.value == "BUY"
            and updated.status.is_terminal
            and updated.limit_price is not None
        ):
            unfilled_qty = updated.qty - updated.filled_qty
            release_est = min(
                working_portfolio.reserved_usdt,
                unfilled_qty * updated.limit_price,
            )
            if release_est > _ZERO:
                working_portfolio = working_portfolio.release_cash(release_est)

        repo.upsert_order(updated, run_id=run_id)
        reconciled_orders.append(updated)

    # 2. Check for untracked open orders sitting on the exchange
    tracked_cids = {o.client_order_id for o in repo.list_active_orders()}
    for open_ex in exchange.fetch_open_orders():
        if open_ex.client_order_id not in tracked_cids:
            mismatches.append(
                f"UNTRACKED_EXCHANGE_OPEN_ORDER: cid={open_ex.client_order_id} "
                f"ex_id={open_ex.exchange_order_id} symbol={open_ex.symbol}"
            )

    # 3. Compare spot balances against local PortfolioState
    balance = exchange.fetch_balance()
    for sym, rules in sorted(rules_by_symbol.items()):
        pos = working_portfolio.positions.get(sym)
        dust_bal = working_portfolio.dust.get(sym)
        expected_base = (pos.qty if pos is not None else _ZERO) + (
            dust_bal.qty if dust_bal is not None else _ZERO
        )
        actual_base = balance.total.get(sym.base, _ZERO)
        diff = abs(actual_base - expected_base)
        if diff > rules.min_amount:
            mismatches.append(
                f"BASE_BALANCE_MISMATCH({sym.base}): local={expected_base} "
                f"exchange={actual_base} diff={diff} > min_amount={rules.min_amount}"
            )

    actual_quote = balance.total.get(quote_currency.upper(), _ZERO)
    expected_quote = working_portfolio.total_cash_usdt
    quote_diff = abs(actual_quote - expected_quote)
    if quote_diff > quote_tolerance_usdt:
        mismatches.append(
            f"QUOTE_BALANCE_MISMATCH({quote_currency}): local={expected_quote} "
            f"exchange={actual_quote} diff={quote_diff} > tol={quote_tolerance_usdt}"
        )

    clean = len(mismatches) == 0
    if not clean:
        repo.set_flag(FLAG_RECONCILIATION_HALTED, "true", updated_at=utc_now)
        _logger.error("reconciliation_mismatch", mismatches=list(mismatches))
    else:
        repo.set_flag(FLAG_RECONCILIATION_HALTED, "false", updated_at=utc_now)
        _logger.info("reconciliation_clean", reconciled_orders=len(reconciled_orders))

    return ReconciliationReport(
        clean=clean,
        reconciled_orders=tuple(reconciled_orders),
        mismatches=tuple(mismatches),
        portfolio=working_portfolio,
    )
