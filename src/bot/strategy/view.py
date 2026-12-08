"""Lookahead-proof market data view capped strictly at a decision bar timestamp."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pandas as pd

from bot.data.validation import OHLCV_COLUMNS
from bot.domain import InvalidDomainValueError, Symbol, Timeframe, ensure_utc


class MarketView:
    """Read-only OHLCV view truncated to timestamps <= decision_bar_ts."""

    def __init__(
        self,
        *,
        symbol: Symbol,
        timeframe: Timeframe,
        frame: pd.DataFrame,
        decision_bar_ts: datetime,
    ) -> None:
        self.symbol = symbol
        self.timeframe = timeframe
        self.decision_bar_ts = ensure_utc(decision_bar_ts)
        self._snapshot_ts: datetime | None = None
        self._snapshot_close: Decimal | None = None
        self._frame: pd.DataFrame | None = None

        missing = [c for c in OHLCV_COLUMNS if c not in frame.columns]
        if missing:
            raise InvalidDomainValueError(f"MarketView missing columns: {missing}")

        if frame.empty:
            self._frame = frame[list(OHLCV_COLUMNS)].copy()
        else:
            ts_raw = frame["timestamp"]
            is_utc_dt = (
                isinstance(ts_raw.dtype, pd.DatetimeTZDtype) and str(ts_raw.dtype.tz) == "UTC"
            )
            ts_col = ts_raw if is_utc_dt else pd.to_datetime(ts_raw, utc=True)
            if len(ts_col) > 1:
                if not ts_col.is_monotonic_increasing:
                    raise InvalidDomainValueError("MarketView frame timestamps must be monotonic")
                if ts_col.duplicated().any():
                    raise InvalidDomainValueError("MarketView frame contains duplicate timestamps")
            capped = frame.loc[ts_col <= self.decision_bar_ts, list(OHLCV_COLUMNS)].copy()
            if not is_utc_dt:
                capped["timestamp"] = pd.to_datetime(capped["timestamp"], utc=True)
            self._frame = capped.reset_index(drop=True)

    @classmethod
    def from_dataframe(
        cls,
        symbol: Symbol,
        timeframe: Timeframe,
        df: pd.DataFrame,
        decision_bar_ts: datetime,
    ) -> MarketView:
        """Create a MarketView sliced strictly at decision_bar_ts (no future leakage)."""
        return cls(
            symbol=symbol,
            timeframe=timeframe,
            frame=df,
            decision_bar_ts=decision_bar_ts,
        )

    @classmethod
    def for_snapshot(
        cls,
        symbol: Symbol,
        timeframe: Timeframe,
        bar_ts: datetime,
        close: Decimal,
    ) -> MarketView:
        """Create a zero-DataFrame-allocation view backed by a precomputed bar snapshot."""
        utc_ts = ensure_utc(bar_ts)
        inst = cls.__new__(cls)
        inst.symbol = symbol
        inst.timeframe = timeframe
        inst.decision_bar_ts = utc_ts
        inst._snapshot_ts = utc_ts
        inst._snapshot_close = close
        inst._frame = None
        return inst

    @property
    def bar_count(self) -> int:
        """Return number of closed bars available up to decision_bar_ts."""
        if self._frame is None:
            return 1 if self._snapshot_ts is not None else 0
        return len(self._frame)

    @property
    def is_empty(self) -> bool:
        """Return True if no bars exist up to decision_bar_ts."""
        if self._frame is None:
            return self._snapshot_ts is None
        return self._frame.empty

    @property
    def latest_bar_ts(self) -> datetime | None:
        """Return the UTC open timestamp of the latest available bar, or None."""
        if self._frame is None:
            return self._snapshot_ts
        if self._frame.empty:
            return None
        ts = self._frame["timestamp"].iloc[-1]
        return ts.to_pydatetime().astimezone(UTC)

    @property
    def latest_close(self) -> Decimal:
        """Return the latest bar's close price as an exact Decimal."""
        if self._frame is None:
            if self._snapshot_close is None:
                raise InvalidDomainValueError(f"MarketView for {self.symbol} is empty")
            return self._snapshot_close
        if self._frame.empty:
            raise InvalidDomainValueError(f"MarketView for {self.symbol} is empty")
        return Decimal(str(self._frame["close"].iloc[-1]))

    @property
    def open(self) -> pd.Series[float]:
        """Return a copy of the open price series."""
        assert self._frame is not None
        return self._frame["open"].astype("float64").copy()

    @property
    def high(self) -> pd.Series[float]:
        """Return a copy of the high price series."""
        assert self._frame is not None
        return self._frame["high"].astype("float64").copy()

    @property
    def low(self) -> pd.Series[float]:
        """Return a copy of the low price series."""
        assert self._frame is not None
        return self._frame["low"].astype("float64").copy()

    @property
    def close(self) -> pd.Series[float]:
        """Return a copy of the close price series."""
        assert self._frame is not None
        return self._frame["close"].astype("float64").copy()

    @property
    def volume(self) -> pd.Series[float]:
        """Return a copy of the volume series."""
        assert self._frame is not None
        return self._frame["volume"].astype("float64").copy()

    @property
    def timestamps(self) -> pd.Series[pd.Timestamp]:
        """Return a copy of the UTC timestamp series."""
        assert self._frame is not None
        return self._frame["timestamp"].copy()
