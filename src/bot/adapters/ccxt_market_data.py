"""CCXT-backed market data adapter with retry/backoff and MarketRules mapping."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

import ccxt
import structlog

from bot.data.ports import OrderBookSnapshot, TickerSnapshot
from bot.domain import Candle, MarketRules, Symbol, Timeframe

_logger = structlog.get_logger(__name__)
_TICK_SIZE_MODE = getattr(ccxt, "TICK_SIZE", 4)
_DECIMAL_PLACES_MODE = getattr(ccxt, "DECIMAL_PLACES", 2)


class CcxtPublicClient(Protocol):
    """Subset of CCXT exchange methods used by CcxtMarketDataAdapter."""

    precisionMode: int

    def load_markets(self, reload: bool = False) -> dict[str, Any]: ...

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str = "1m",
        since: int | None = None,
        limit: int | None = None,
    ) -> list[list[float | int]]: ...

    def fetch_order_book(self, symbol: str, limit: int | None = None) -> dict[str, Any]: ...

    def fetch_ticker(self, symbol: str) -> dict[str, Any]: ...


def _to_step_decimal(raw_val: Any, precision_mode: int) -> Decimal:
    if raw_val is None:
        raise ValueError("missing precision value in market metadata")
    if precision_mode == _DECIMAL_PLACES_MODE:
        places = int(raw_val)
        return Decimal("10") ** (-places)
    # TICK_SIZE (or explicit float/string tick)
    return Decimal(str(raw_val))


def _to_optional_decimal(raw_val: Any, default: str = "0") -> Decimal:
    if raw_val is None:
        return Decimal(default)
    return Decimal(str(raw_val))


class CcxtMarketDataAdapter:
    """MarketDataPort implementation backed by CCXT (default: Bybit Spot)."""

    def __init__(
        self,
        *,
        client: CcxtPublicClient | None = None,
        max_retries: int = 3,
        base_backoff_seconds: float = 1.0,
        metadata_refresh_hours: int = 24,
        sleep_fn: Callable[[float], None] = time.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self._client: CcxtPublicClient = (
            client
            if client is not None
            else ccxt.bybit({"enableRateLimit": True, "options": {"defaultType": "spot"}})
        )
        self._max_retries = max_retries
        self._base_backoff = base_backoff_seconds
        self._metadata_ttl = timedelta(hours=metadata_refresh_hours)
        self._sleep = sleep_fn
        self._jitter = jitter_fn
        self._markets_cache: dict[Symbol, MarketRules] | None = None
        self._markets_loaded_at: datetime | None = None

    def _with_retries[T](self, op_name: str, fn: Callable[[], T]) -> T:
        attempt = 0
        while True:
            try:
                return fn()
            except (ccxt.RateLimitExceeded, ccxt.NetworkError, ccxt.ExchangeNotAvailable) as exc:
                if attempt >= self._max_retries:
                    raise
                delay = (self._base_backoff * (2**attempt)) + self._jitter(0.0, 0.25)
                attempt += 1
                _logger.warning(
                    "market_data_retry",
                    operation=op_name,
                    attempt=attempt,
                    delay_seconds=round(delay, 3),
                    error=str(exc),
                )
                self._sleep(delay)

    def load_markets(self, *, force_refresh: bool = False) -> dict[Symbol, MarketRules]:
        """Load spot MarketRules from CCXT, caching for metadata_refresh_hours."""
        now = datetime.now(UTC)
        if (
            not force_refresh
            and self._markets_cache is not None
            and self._markets_loaded_at is not None
            and (now - self._markets_loaded_at) < self._metadata_ttl
        ):
            return dict(self._markets_cache)

        raw_markets = self._with_retries(
            "load_markets",
            lambda: self._client.load_markets(reload=force_refresh),
        )
        precision_mode = getattr(self._client, "precisionMode", _TICK_SIZE_MODE)
        parsed: dict[Symbol, MarketRules] = {}
        for sym_str, meta in raw_markets.items():
            if not isinstance(meta, dict):
                continue
            if meta.get("spot") is False or "/" not in sym_str:
                continue
            # Skip derivative settle-suffixed symbols like BTC/USDT:USDT if present
            if ":" in sym_str:
                continue
            symbol = Symbol.parse(sym_str)
            precision = meta.get("precision", {})
            limits = meta.get("limits", {})
            amount_limits = limits.get("amount", {})
            cost_limits = limits.get("cost", {})
            if precision.get("amount") is None or precision.get("price") is None:
                continue
            parsed[symbol] = MarketRules(
                symbol=symbol,
                step_size=_to_step_decimal(precision["amount"], precision_mode),
                tick_size=_to_step_decimal(precision["price"], precision_mode),
                min_amount=_to_optional_decimal(amount_limits.get("min"), "0"),
                min_cost=_to_optional_decimal(cost_limits.get("min"), "0"),
                active=bool(meta.get("active", True)),
            )
        self._markets_cache = parsed
        self._markets_loaded_at = now
        return dict(parsed)

    def fetch_ohlcv(
        self,
        symbol: Symbol,
        timeframe: Timeframe,
        *,
        since_ms: int | None = None,
        limit: int | None = None,
    ) -> list[Candle]:
        """Fetch OHLCV rows from CCXT and map into immutable Candle objects."""
        rows = self._with_retries(
            "fetch_ohlcv",
            lambda: self._client.fetch_ohlcv(
                symbol.value,
                timeframe=timeframe.value,
                since=since_ms,
                limit=limit,
            ),
        )
        candles: list[Candle] = []
        for row in rows:
            ts_ms, o, h, low, c, v = row[:6]
            ts = datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=UTC)
            candles.append(
                Candle(
                    symbol=symbol,
                    timeframe=timeframe,
                    timestamp=ts,
                    open=Decimal(str(o)),
                    high=Decimal(str(h)),
                    low=Decimal(str(low)),
                    close=Decimal(str(c)),
                    volume=Decimal(str(v)),
                )
            )
        return candles

    def fetch_order_book(self, symbol: Symbol, *, limit: int = 5) -> OrderBookSnapshot:
        """Fetch top-of-book bid/ask snapshot."""
        book = self._with_retries(
            "fetch_order_book",
            lambda: self._client.fetch_order_book(symbol.value, limit=limit),
        )
        bids = book.get("bids") or []
        asks = book.get("asks") or []
        if not bids or not asks:
            raise ValueError(f"empty order book for {symbol}")
        ts_ms = book.get("timestamp")
        ts = (
            datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=UTC)
            if ts_ms is not None
            else datetime.now(UTC)
        )
        return OrderBookSnapshot(
            symbol=symbol,
            best_bid=Decimal(str(bids[0][0])),
            best_ask=Decimal(str(asks[0][0])),
            timestamp=ts,
        )

    def fetch_ticker(self, symbol: Symbol) -> TickerSnapshot:
        """Fetch latest spot ticker snapshot."""
        raw = self._with_retries(
            "fetch_ticker",
            lambda: self._client.fetch_ticker(symbol.value),
        )
        ts_ms = raw.get("timestamp")
        ts = (
            datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=UTC)
            if ts_ms is not None
            else datetime.now(UTC)
        )
        last_val = raw.get("last") or raw.get("close")
        if last_val is None:
            raise ValueError(f"ticker missing last price for {symbol}")
        bid_val = raw.get("bid")
        ask_val = raw.get("ask")
        return TickerSnapshot(
            symbol=symbol,
            last=Decimal(str(last_val)),
            bid=Decimal(str(bid_val)) if bid_val is not None else None,
            ask=Decimal(str(ask_val)) if ask_val is not None else None,
            timestamp=ts,
        )
