"""Emergency kill-switch and manual flatten execution helper."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

import structlog

from bot.domain import MarketRules, PortfolioState, Side, Symbol, ensure_utc, quantize_qty
from bot.execution.oms import FLAG_KILL_SWITCH_ACTIVE, ExecutionEngine, ExecutionOutcome
from bot.execution.ports import ExchangePort
from bot.risk import OrderProposal
from bot.storage import SqliteStateRepository

_logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class FlattenReport:
    """Outcome of canceling open orders and liquidating all non-dust spot positions."""

    canceled_open_orders: int
    sell_outcomes: tuple[ExecutionOutcome, ...]
    portfolio: PortfolioState


def flatten_all(
    *,
    exchange: ExchangePort,
    repo: SqliteStateRepository,
    engine: ExecutionEngine,
    portfolio: PortfolioState,
    rules_by_symbol: Mapping[Symbol, MarketRules],
    now_utc: datetime,
    reason: str = "MANUAL_FLATTEN",
) -> FlattenReport:
    """Cancel all exchange open orders and market/emergency-limit sell all open positions."""
    utc_now = ensure_utc(now_utc)
    repo.set_flag(FLAG_KILL_SWITCH_ACTIVE, "true", updated_at=utc_now)
    _logger.critical("flatten_all_triggered", reason=reason)

    canceled_count = 0
    working_portfolio = portfolio
    for sym, rules in sorted(rules_by_symbol.items()):
        working_portfolio = engine.cancel_protective_stops(
            sym,
            portfolio=working_portfolio,
            rules=rules,
            now_utc=utc_now,
        )

    for open_ord in exchange.fetch_open_orders():
        exchange.cancel_order(
            exchange_order_id=open_ord.exchange_order_id,
            client_order_id=open_ord.client_order_id,
            symbol=open_ord.symbol,
        )
        canceled_count += 1

    outcomes: list[ExecutionOutcome] = []

    for sym in sorted(working_portfolio.positions.keys()):
        pos = working_portfolio.positions.get(sym)
        pos_rules = rules_by_symbol.get(sym)
        if pos is None or pos_rules is None:
            continue

        sell_qty = quantize_qty(pos.qty, pos_rules)
        if sell_qty < pos_rules.min_amount:
            continue

        book = exchange.fetch_order_book(sym)
        if sell_qty * book.best_bid < pos_rules.min_cost:
            continue

        proposal = OrderProposal(
            symbol=sym,
            side=Side.SELL,
            qty=sell_qty,
            reference_price=book.best_bid,
            notional_usdt=sell_qty * book.best_bid,
        )
        outcome = engine.execute_proposal(
            proposal,
            pos_rules,
            working_portfolio,
            bar_ts=utc_now,
            now_utc=utc_now,
            book=book,
            seq=99,
            is_emergency=True,
        )
        outcomes.append(outcome)
        working_portfolio = outcome.portfolio

    return FlattenReport(
        canceled_open_orders=canceled_count,
        sell_outcomes=tuple(outcomes),
        portfolio=working_portfolio,
    )
