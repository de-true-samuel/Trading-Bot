"""Core immutable domain value objects and invariants."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from bot.domain.errors import InvalidDomainValueError

_ZERO = Decimal("0")


def ensure_utc(dt: datetime) -> datetime:
    """Validate that a datetime is timezone-aware UTC and normalize to datetime.UTC."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise InvalidDomainValueError(f"naive datetime is forbidden; got {dt!r}")
    if dt.utcoffset() != timedelta(0):
        raise InvalidDomainValueError(f"datetime must be UTC (offset 0); got {dt!r}")
    return dt.astimezone(UTC)


def ensure_finite_decimal(value: Decimal, field_name: str) -> Decimal:
    """Validate that a Decimal is finite (not NaN or Infinity)."""
    if not value.is_finite():
        raise InvalidDomainValueError(f"{field_name} must be a finite Decimal; got {value!r}")
    return value


class Side(StrEnum):
    """Order or fill side."""

    BUY = "BUY"
    SELL = "SELL"


class OrderType(StrEnum):
    """Supported order execution types."""

    LIMIT = "LIMIT"
    MARKET = "MARKET"
    STOP_LIMIT = "STOP_LIMIT"


class TimeInForce(StrEnum):
    """Order time-in-force policy."""

    GTC = "GTC"
    IOC = "IOC"


class Timeframe(StrEnum):
    """Supported candle intervals."""

    H4 = "4h"

    @property
    def duration(self) -> timedelta:
        """Return exact timedelta length of one bar."""
        if self is Timeframe.H4:
            return timedelta(hours=4)
        raise InvalidDomainValueError(f"unsupported timeframe: {self}")

    @property
    def seconds(self) -> int:
        """Return bar duration in integer seconds."""
        return int(self.duration.total_seconds())


def is_timeframe_aligned(dt: datetime, timeframe: Timeframe) -> bool:
    """Return True if UTC datetime falls cleanly on a timeframe boundary."""
    utc_dt = ensure_utc(dt)
    epoch_seconds = int(utc_dt.timestamp())
    return utc_dt.microsecond == 0 and (epoch_seconds % timeframe.seconds) == 0


@dataclass(frozen=True, slots=True, order=True)
class Symbol:
    """Validated spot trading pair in BASE/QUOTE form."""

    base: str
    quote: str

    def __post_init__(self) -> None:
        base_clean = self.base.strip().upper()
        quote_clean = self.quote.strip().upper()
        if not base_clean or not quote_clean:
            raise InvalidDomainValueError(
                f"symbol base and quote must be non-empty; got {self.base!r}/{self.quote!r}"
            )
        if "/" in base_clean or "/" in quote_clean or base_clean == quote_clean:
            raise InvalidDomainValueError(f"invalid symbol pair {base_clean!r}/{quote_clean!r}")
        object.__setattr__(self, "base", base_clean)
        object.__setattr__(self, "quote", quote_clean)

    @classmethod
    def parse(cls, raw: str) -> Symbol:
        """Parse 'BTC/USDT' into a validated Symbol."""
        parts = raw.strip().split("/")
        if len(parts) != 2:
            raise InvalidDomainValueError(f"invalid symbol '{raw}'; expected BASE/QUOTE")
        return cls(base=parts[0], quote=parts[1])

    @property
    def value(self) -> str:
        """Return canonical 'BASE/QUOTE' string."""
        return f"{self.base}/{self.quote}"

    @property
    def code(self) -> str:
        """Return compact 'BASEQUOTE' identifier without separator."""
        return f"{self.base}{self.quote}"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class Candle:
    """Immutable OHLCV bar anchored at its UTC open timestamp."""

    symbol: Symbol
    timeframe: Timeframe
    timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal

    def __post_init__(self) -> None:
        utc_ts = ensure_utc(self.timestamp)
        object.__setattr__(self, "timestamp", utc_ts)

        o = ensure_finite_decimal(self.open, "open")
        h = ensure_finite_decimal(self.high, "high")
        low = ensure_finite_decimal(self.low, "low")
        c = ensure_finite_decimal(self.close, "close")
        v = ensure_finite_decimal(self.volume, "volume")

        if low <= _ZERO or o <= _ZERO or h <= _ZERO or c <= _ZERO:
            raise InvalidDomainValueError("candle OHLC prices must all be strictly positive")
        if h < max(o, c):
            raise InvalidDomainValueError(f"candle high ({h}) < max(open={o}, close={c})")
        if low > min(o, c):
            raise InvalidDomainValueError(f"candle low ({low}) > min(open={o}, close={c})")
        if v < _ZERO:
            raise InvalidDomainValueError(f"candle volume cannot be negative: {v}")

    @property
    def close_timestamp(self) -> datetime:
        """Return the UTC timestamp at which this bar closes."""
        return self.timestamp + self.timeframe.duration


@dataclass(frozen=True, slots=True)
class MarketRules:
    """Exchange-imposed precision and minimum order size filters for a symbol."""

    symbol: Symbol
    step_size: Decimal
    tick_size: Decimal
    min_amount: Decimal
    min_cost: Decimal
    active: bool = True

    def __post_init__(self) -> None:
        step = ensure_finite_decimal(self.step_size, "step_size")
        tick = ensure_finite_decimal(self.tick_size, "tick_size")
        min_amt = ensure_finite_decimal(self.min_amount, "min_amount")
        min_c = ensure_finite_decimal(self.min_cost, "min_cost")

        if step <= _ZERO:
            raise InvalidDomainValueError(f"step_size must be > 0; got {step}")
        if tick <= _ZERO:
            raise InvalidDomainValueError(f"tick_size must be > 0; got {tick}")
        if min_amt < _ZERO:
            raise InvalidDomainValueError(f"min_amount must be >= 0; got {min_amt}")
        if min_c < _ZERO:
            raise InvalidDomainValueError(f"min_cost must be >= 0; got {min_c}")
