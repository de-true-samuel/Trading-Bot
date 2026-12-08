"""Risk management decision models and circuit-breaker state."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.domain import Side, Symbol
from bot.strategy import ExitReason


@dataclass(frozen=True, slots=True)
class CircuitBreakerState:
    """Account-level risk halt and daily pause state."""

    daily_entries_paused: bool
    kill_switch_triggered: bool
    consecutive_rejections: int
    halted_reason: str | None = None

    @property
    def entries_allowed(self) -> bool:
        """Return True if no circuit breaker is blocking new entries."""
        return (
            not self.daily_entries_paused
            and not self.kill_switch_triggered
            and self.halted_reason is None
        )


@dataclass(frozen=True, slots=True)
class OrderProposal:
    """Risk-approved, exchange-quantized order intent ready for execution."""

    symbol: Symbol
    side: Side
    qty: Decimal
    reference_price: Decimal
    notional_usdt: Decimal
    initial_stop_price: Decimal | None = None
    exit_reason: ExitReason | None = None


@dataclass(frozen=True, slots=True)
class RiskDecision:
    """Outcome of RiskManager sizing and guardrail evaluation."""

    approved: bool
    proposal: OrderProposal | None
    rejection_reason: str | None = None
