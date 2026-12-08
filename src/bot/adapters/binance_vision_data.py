"""Public Binance Vision market-data-only OHLCV adapter (no API keys required)."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import structlog

from bot.data import OrderBookSnapshot, TickerSnapshot
from bot.domain import Candle, MarketRules, Symbol, Timeframe

_DEFAULT_BASE_URL = "https://data-api.binance.vision"
_logger = structlog.get_logger(__name__)


def _parse_binance_ts(raw_ts: int | float) -> datetime:
    """Parse Binance epoch timestamp supporting both ms (13-digit) and us (16-digit)."""
    ts_num = float(raw_ts)
    if ts_num > 1e14:
        return datetime.fromtimestamp(ts_num / 1_000_000.0, tz=UTC)
    return datetime.fromtimestamp(ts_num / 1_000.0, tz=UTC)


class BinanceVisionDataAdapter:
    """MarketDataPort-compatible public historical OHLCV adapter via data-api.binance.vision."""

    def __init__(
        self,
        *,
        base_url: str = _DEFAULT_BASE_URL,
        timeout_seconds: float = 15.0,
        max_retries: int = 3,
        base_backoff_seconds: float = 1.0,
        client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client if client is not None else httpx.Client(timeout=timeout_seconds)
        self._max_retries = max_retries
        self._base_backoff = base_backoff_seconds
        self._sleep = sleep_fn
        self._jitter = jitter_fn

    def close(self) -> None:
        """Close underlying HTTP client if owned."""
        if self._owns_client:
            self._client.close()

    def _get_json(self, path: str, params: dict[str, Any]) -> Any:
        url = f"{self._base_url}{path}"
        attempt = 0
        while True:
            try:
                resp = self._client.get(url, params=params)
                if resp.status_code in {418, 429, 500, 502, 503, 504}:
                    raise httpx.HTTPStatusError(
                        f"retryable status {resp.status_code}",
                        request=resp.request,
                        response=resp,
                    )
                resp.raise_for_status()
                return resp.json()
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                if attempt >= self._max_retries:
                    raise
                delay = (self._base_backoff * (2**attempt)) + self._jitter(0.0, 0.25)
                attempt += 1
                _logger.warning(
                    "binance_vision_retry",
                    path=path,
                    attempt=attempt,
                    delay_seconds=round(delay, 3),
                    error=str(exc),
                )
                self._sleep(delay)

    def load_markets(self, *, force_refresh: bool = False) -> dict[Symbol, MarketRules]:
        """Historical-only adapter does not supply broker execution MarketRules."""
        _ = force_refresh
        raise NotImplementedError("BinanceVisionDataAdapter is for public OHLCV history only")

    def fetch_ohlcv(
        self,
        symbol: Symbol,
        timeframe: Timeframe,
        *,
        since_ms: int | None = None,
        limit: int | None = None,
    ) -> list[Candle]:
        """Fetch historical spot klines from /api/v3/klines."""
        params: dict[str, Any] = {
            "symbol": symbol.code,
            "interval": timeframe.value,
            "limit": min(limit, 1000) if limit is not None else 1000,
        }
        if since_ms is not None:
            params["startTime"] = since_ms

        rows = self._get_json("/api/v3/klines", params)
        candles: list[Candle] = []
        for row in rows:
            ts = _parse_binance_ts(row[0])
            candles.append(
                Candle(
                    symbol=symbol,
                    timeframe=timeframe,
                    timestamp=ts,
                    open=Decimal(str(row[1])),
                    high=Decimal(str(row[2])),
                    low=Decimal(str(row[3])),
                    close=Decimal(str(row[4])),
                    volume=Decimal(str(row[5])),
                )
            )
        return candles

    def fetch_order_book(self, symbol: Symbol, *, limit: int = 5) -> OrderBookSnapshot:
        """Fetch top-of-book quote from /api/v3/depth."""
        data = self._get_json("/api/v3/depth", {"symbol": symbol.code, "limit": limit})
        bids = data.get("bids") or []
        asks = data.get("asks") or []
        if not bids or not asks:
            raise ValueError(f"empty Binance order book for {symbol}")
        return OrderBookSnapshot(
            symbol=symbol,
            best_bid=Decimal(str(bids[0][0])),
            best_ask=Decimal(str(asks[0][0])),
            timestamp=datetime.now(UTC),
        )

    def fetch_ticker(self, symbol: Symbol) -> TickerSnapshot:
        """Fetch latest price from /api/v3/ticker/bookTicker."""
        data = self._get_json("/api/v3/ticker/bookTicker", {"symbol": symbol.code})
        bid = Decimal(str(data["bidPrice"]))
        ask = Decimal(str(data["askPrice"]))
        mid = (bid + ask) / Decimal("2")
        return TickerSnapshot(
            symbol=symbol,
            last=mid,
            bid=bid,
            ask=ask,
            timestamp=datetime.now(UTC),
        )
