from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from bot.data import (
    OrderBookSnapshot,
    TickerSnapshot,
    candles_to_dataframe,
    dataframe_to_candles,
    filter_closed_candles,
    is_bar_closed,
    validate_ohlcv_frame,
)
from bot.domain import Candle, InvalidDomainValueError, Symbol, Timeframe

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")


def _candle(ts: datetime, close: str = "50500") -> Candle:
    return Candle(
        symbol=_BTC,
        timeframe=Timeframe.H4,
        timestamp=ts,
        open=Decimal("50000"),
        high=Decimal("51000"),
        low=Decimal("49500"),
        close=Decimal(close),
        volume=Decimal("100"),
    )


def test_order_book_and_ticker_snapshots() -> None:
    book = OrderBookSnapshot(
        symbol=_BTC,
        best_bid=Decimal("50000"),
        best_ask=Decimal("50050"),
        timestamp=_T0,
    )
    assert book.mid_price == Decimal("50025")
    assert book.spread_pct == Decimal("50") / Decimal("50025")

    with pytest.raises(InvalidDomainValueError, match="crossed"):
        OrderBookSnapshot(_BTC, Decimal("50050"), Decimal("50000"), _T0)

    ticker = TickerSnapshot(_BTC, Decimal("50020"), Decimal("50000"), Decimal("50050"), _T0)
    assert ticker.last == Decimal("50020")
    with pytest.raises(InvalidDomainValueError, match="crossed"):
        TickerSnapshot(_BTC, Decimal("50020"), Decimal("50060"), Decimal("50050"), _T0)


def test_is_bar_closed_and_filtering() -> None:
    bar_open = _T0
    assert not is_bar_closed(
        bar_open, Timeframe.H4, _T0 + timedelta(hours=4, seconds=4), grace_seconds=5
    )
    assert is_bar_closed(
        bar_open, Timeframe.H4, _T0 + timedelta(hours=4, seconds=5), grace_seconds=5
    )

    c1 = _candle(_T0)
    c2 = _candle(_T0 + timedelta(hours=4))
    closed = filter_closed_candles(
        [c1, c2],
        Timeframe.H4,
        _T0 + timedelta(hours=4, seconds=10),
        grace_seconds=5,
    )
    assert closed == [c1]


def test_candles_dataframe_roundtrip_and_validation() -> None:
    c1 = _candle(_T0, "50200")
    c2 = _candle(_T0 + timedelta(hours=4), "50600")
    df = candles_to_dataframe([c2, c1])  # out of order -> sorted
    report = validate_ohlcv_frame(df, Timeframe.H4)
    assert report.valid is True
    assert report.row_count == 2
    assert report.start_ts == _T0
    assert report.end_ts == _T0 + timedelta(hours=4)
    assert report.missing_timestamps == ()

    roundtrip = dataframe_to_candles(df, _BTC, Timeframe.H4)
    assert roundtrip == [c1, c2]


def test_validate_ohlcv_frame_rejects_gaps_and_corrupt_rows() -> None:
    c1 = _candle(_T0)
    c3 = _candle(_T0 + timedelta(hours=8))
    df_gap = candles_to_dataframe([c1, c3])

    strict_report = validate_ohlcv_frame(df_gap, Timeframe.H4, allow_gaps=False)
    assert strict_report.valid is False
    assert strict_report.missing_timestamps == (_T0 + timedelta(hours=4),)
    assert any("DATA_GAP" in err for err in strict_report.errors)

    lenient_report = validate_ohlcv_frame(df_gap, Timeframe.H4, allow_gaps=True)
    assert lenient_report.valid is True
    assert lenient_report.missing_timestamps == (_T0 + timedelta(hours=4),)

    empty_df = candles_to_dataframe([])
    assert validate_ohlcv_frame(empty_df, Timeframe.H4).valid is False

    bad_cols = pd.DataFrame({"timestamp": [_T0], "open": [1.0]})
    assert validate_ohlcv_frame(bad_cols, Timeframe.H4).valid is False

    naive_df = candles_to_dataframe([c1]).copy()
    naive_df["timestamp"] = naive_df["timestamp"].dt.tz_localize(None)
    assert validate_ohlcv_frame(naive_df, Timeframe.H4).valid is False

    corrupt_df = candles_to_dataframe([c1]).copy()
    corrupt_df.loc[0, "high"] = 49000.0
    corrupt_df.loc[0, "volume"] = -1.0
    bad_rep = validate_ohlcv_frame(corrupt_df, Timeframe.H4)
    assert bad_rep.valid is False
    assert len(bad_rep.errors) >= 2
