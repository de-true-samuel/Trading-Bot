from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from bot.adapters.binance_vision_data import BinanceVisionDataAdapter
from bot.data import ParquetCandleStore, sync_ohlcv
from bot.domain import Symbol, Timeframe

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")


def test_binance_vision_adapter_klines_microseconds_retry_and_sync(tmp_path: Path) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.url.path == "/api/v3/klines":
            attempts += 1
            if attempts == 1:
                return httpx.Response(429, json={"code": -1003, "msg": "rate limit"})
            start_ms = int(request.url.params.get("startTime", "0"))
            limit = int(request.url.params.get("limit", "1000"))
            rows = []
            for i in range(4):
                ts = _T0 + timedelta(hours=4 * i)
                ts_ms = int(ts.timestamp() * 1000)
                if ts_ms < start_ms:
                    continue
                # Include one 16-digit microsecond row to verify us parsing
                raw_ts = ts_ms * 1000 if i == 3 else ts_ms
                rows.append(
                    [
                        raw_ts,
                        "50000",
                        "50500",
                        "49500",
                        "50200",
                        "100",
                        ts_ms + 14399999,
                        "5000000",
                        10,
                    ]
                )
            return httpx.Response(200, json=rows[:limit])
        if request.url.path == "/api/v3/depth":
            return httpx.Response(200, json={"bids": [["50190", "2"]], "asks": [["50200", "1"]]})
        if request.url.path == "/api/v3/ticker/bookTicker":
            return httpx.Response(200, json={"bidPrice": "50190", "askPrice": "50200"})
        return httpx.Response(404)

    sleeps: list[float] = []
    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = BinanceVisionDataAdapter(
        client=client,
        sleep_fn=sleeps.append,
        jitter_fn=lambda a, b: 0.0,
    )

    with pytest.raises(NotImplementedError):
        adapter.load_markets()

    book = adapter.fetch_order_book(_BTC)
    assert book.best_bid == Decimal("50190")
    assert book.best_ask == Decimal("50200")
    ticker = adapter.fetch_ticker(_BTC)
    assert ticker.last == Decimal("50195")

    store = ParquetCandleStore(
        raw_dir=tmp_path / "raw",
        curated_dir=tmp_path / "curated",
        exchange="binance",
    )
    now_utc = _T0 + timedelta(hours=16, seconds=10)
    res = sync_ohlcv(
        adapter,
        store,
        symbols=[_BTC],
        timeframe=Timeframe.H4,
        since_utc=_T0,
        now_utc=now_utc,
        page_limit=2,
    )
    assert sleeps == [1.0]
    assert res[_BTC].new_closed_bars == 4
    assert res[_BTC].validation.valid is True
    assert store.latest_timestamp(_BTC, Timeframe.H4) == _T0 + timedelta(hours=12)
