from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from bot.data import ParquetCandleStore, candles_to_dataframe, validate_ohlcv_frame
from bot.domain import Candle, Symbol, Timeframe

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")


def _candle(ts: datetime, close: str) -> Candle:
    return Candle(
        symbol=_BTC,
        timeframe=Timeframe.H4,
        timestamp=ts,
        open=Decimal("50000"),
        high=Decimal("51000"),
        low=Decimal("49500"),
        close=Decimal(close),
        volume=Decimal("10"),
    )


def test_parquet_store_upsert_dedup_and_latest(tmp_path: Path) -> None:
    store = ParquetCandleStore(
        raw_dir=tmp_path / "raw",
        curated_dir=tmp_path / "curated",
        exchange="bybit",
    )
    assert store.latest_timestamp(_BTC, Timeframe.H4) is None
    with pytest.raises(FileNotFoundError):
        store.load_curated(_BTC, Timeframe.H4)

    c1 = _candle(_T0, "50100")
    c2 = _candle(_T0 + timedelta(hours=4), "50200")
    df1 = candles_to_dataframe([c1, c2])
    store.save_raw_chunk(_BTC, Timeframe.H4, df1)
    store.save_curated(_BTC, Timeframe.H4, df1)
    assert store.latest_timestamp(_BTC, Timeframe.H4) == _T0 + timedelta(hours=4)

    # Upsert overlapping c2 (updated close) + new c3
    c2_upd = _candle(_T0 + timedelta(hours=4), "50250")
    c3 = _candle(_T0 + timedelta(hours=8), "50300")
    df2 = candles_to_dataframe([c2_upd, c3])
    store.save_raw_chunk(_BTC, Timeframe.H4, df2)
    store.save_curated(_BTC, Timeframe.H4, df2)

    loaded = store.load_curated(_BTC, Timeframe.H4)
    assert len(loaded) == 3
    assert loaded.loc[1, "close"] == 50250.0
    assert store.latest_timestamp(_BTC, Timeframe.H4) == _T0 + timedelta(hours=8)
    assert validate_ohlcv_frame(loaded, Timeframe.H4).valid is True
