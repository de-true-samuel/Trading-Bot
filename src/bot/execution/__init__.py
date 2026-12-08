"""Order execution ports, idempotent OMS, reconciliation, and emergency flatten."""

from __future__ import annotations

from bot.execution.flatten import FlattenReport, flatten_all
from bot.execution.oms import (
    FLAG_CONSECUTIVE_REJECTIONS,
    FLAG_KILL_SWITCH_ACTIVE,
    FLAG_RECONCILIATION_HALTED,
    ExecutionEngine,
    ExecutionOutcome,
    compute_hard_stop_prices,
    compute_implementation_shortfall_bps,
    compute_marketable_limit_price,
)
from bot.execution.ports import (
    AccountBalance,
    ExchangeExecutionError,
    ExchangeOrderResult,
    ExchangePort,
    ExchangeRejectedError,
    ExchangeTimeoutError,
    ExchangeTransientError,
)
from bot.execution.reconcile import ReconciliationReport, reconcile_state

__all__ = [
    "FLAG_CONSECUTIVE_REJECTIONS",
    "FLAG_KILL_SWITCH_ACTIVE",
    "FLAG_RECONCILIATION_HALTED",
    "AccountBalance",
    "ExchangeExecutionError",
    "ExchangeOrderResult",
    "ExchangePort",
    "ExchangeRejectedError",
    "ExchangeTimeoutError",
    "ExchangeTransientError",
    "ExecutionEngine",
    "ExecutionOutcome",
    "FlattenReport",
    "ReconciliationReport",
    "compute_hard_stop_prices",
    "compute_implementation_shortfall_bps",
    "compute_marketable_limit_price",
    "flatten_all",
    "reconcile_state",
]
