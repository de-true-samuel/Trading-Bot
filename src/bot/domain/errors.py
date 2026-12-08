"""Pure domain exception hierarchy."""

from __future__ import annotations


class DomainError(Exception):
    """Base error for all pure domain invariant violations."""


class InvalidDomainValueError(DomainError, ValueError):
    """Raised when a domain value object fails validation invariants."""


class InvalidOrderTransitionError(DomainError):
    """Raised when an order attempts an illegal state machine transition."""


class InsufficientBalanceError(DomainError):
    """Raised when cash or asset quantity is insufficient for an operation."""


class DuplicateFillError(DomainError):
    """Raised when the same fill_id is applied more than once to an order."""
