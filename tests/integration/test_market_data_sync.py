from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import ccxt

from bot.adapters.ccxt_market_data import CcxtMarketDataAdapter
from bot.data import ParquetCandleStore, sync_ohlcv
from bot.domain import Symbol, Timeframe

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")
_ETH = Symbol.parse("ETH/USDT")


class _FakeCcxtClient:
    def __init__(self) -> None:
        self.precisionMode: int = getattr(ccxt, "TICK_SIZE", 4)
        self.ohlcv_calls: list[tuple[str, str, int | None, int | None]] = []
        self._fail_once = True
        self._rows: dict[str, list[list[float | int]]] = {
            "BTC/USDT": [
                [
                    int((_T0 + timedelta(hours=4 * i)).timestamp() * 1000),
                    50000,
                    50500,
                    49500,
                    50200,
                    10,
                ]
                for i in range(5)  # bars 0, 4h, 8h, 12h, 16h
            ],
            "ETH/USDT": [
                [int((_T0 + timedelta(hours=4 * i)).timestamp() * 1000), 3000, 3050, 2950, 3020, 50]
                for i in range(5)
            ],
        }

    def load_markets(self, reload: bool = False) -> dict[str, object]:
        _ = reload
        return {
            "BTC/USDT": {
                "spot": True,
                "active": True,
                "precision": {"amount": 0.0001, "price": 0.1},
                "limits": {"amount": {"min": 0.0001}, "cost": {"min": 10}},
            },
            "ETH/USDT": {
                "spot": True,
                "active": True,
                "precision": {"amount": 0.001, "price": 0.01},
                "limits": {"amount": {"min": 0.001}, "cost": {"min": 5}},
            },
            "BTC/USDT:USDT": {
                "spot": False,
                "active": True,
                "precision": {"amount": 0.001, "price": 0.1},
                "limits": {"amount": {"min": 0.001}, "cost": {"min": 5}},
            },
        }

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str = "1m",
        since: int | None = None,
        limit: int | None = None,
    ) -> list[list[float | int]]:
        self.ohlcv_calls.append((symbol, timeframe, since, limit))
        if self._fail_once:
            self._fail_once = False
            raise ccxt.RateLimitExceeded("429 simulated")
        rows = self._rows[symbol]
        filtered = [r for r in rows if since is None or r[0] >= since]
        return filtered[:limit] if limit is not None else filtered

    def fetch_order_book(self, symbol: str, limit: int | None = None) -> dict[str, object]:
        _ = (symbol, limit)
        return {
            "bids": [[50190.0, 2.0]],
            "asks": [[50210.0, 1.5]],
            "timestamp": int(_T0.timestamp() * 1000),
        }

    def fetch_ticker(self, symbol: str) -> dict[str, object]:
        _ = symbol
        return {
            "last": 50200.0,
            "bid": 50190.0,
            "ask": 50210.0,
            "timestamp": int(_T0.timestamp() * 1000),
        }


def test_adapter_load_markets_retry_and_snapshots() -> None:
    client = _FakeCcxtClient()
    sleeps: list[float] = []
    adapter = CcxtMarketDataAdapter(
        client=client,
        sleep_fn=sleeps.append,
        jitter_fn=lambda a, b: 0.0,
    )
    markets = adapter.load_markets()
    assert set(markets.keys()) == {_BTC, _ETH}
    assert markets[_BTC].step_size == Decimal("0.0001")
    assert markets[_BTC].tick_size == Decimal("0.1")
    assert markets[_BTC].min_cost == Decimal("10")

    candles = adapter.fetch_ohlcv(_BTC, Timeframe.H4, limit=2)
    assert len(candles) == 2
    assert sleeps == [1.0]  # retried once on 429

    book = adapter.fetch_order_book(_BTC)
    assert book.best_bid == Decimal("50190.0")
    assert book.best_ask == Decimal("50210.0")

    ticker = adapter.fetch_ticker(_BTC)
    assert ticker.last == Decimal("50200.0")


def test_sync_ohlcv_paginates_filters_unclosed_and_resumes(tmp_path: Path) -> None:
    client = _FakeCcxtClient()
    adapter = CcxtMarketDataAdapter(
        client=client,
        sleep_fn=lambda _: None,
        jitter_fn=lambda a, b: 0.0,
    )
    store = ParquetCandleStore(
        raw_dir=tmp_path / "raw",
        curated_dir=tmp_path / "curated",
        exchange="bybit",
    )

    # now_utc = _T0 + 16h + 10s => bars 0h, 4h, 8h, 12h are closed; 16h bar is NOT closed yet!
    now_1 = _T0 + timedelta(hours=16, seconds=10)
    res_1 = sync_ohlcv(
        adapter,
        store,
        symbols=[_BTC, _ETH],
        timeframe=Timeframe.H4,
        since_utc=_T0,
        now_utc=now_1,
        page_limit=2,
    )
    assert res_1[_BTC].new_closed_bars == 4
    assert res_1[_BTC].total_curated_bars == 4
    assert res_1[_BTC].validation.valid is True
    assert store.latest_timestamp(_BTC, Timeframe.H4) == _T0 + timedelta(hours=12)

    # Advance clock past 16h bar close (+5s grace) -> incremental sync picks up only bar 16h
    now_2 = _T0 + timedelta(hours=20, seconds=10)
    res_2 = sync_ohlcv(
        adapter,
        store,
        symbols=[_BTC],
        timeframe=Timeframe.H4,
        since_utc=_T0,
        now_utc=now_2,
        page_limit=2,
    )
    assert res_2[_BTC].new_closed_bars == 1
    assert res_2[_BTC].total_curated_bars == 5
    assert store.latest_timestamp(_BTC, Timeframe.H4) == _T0 + timedelta(hours=16)
