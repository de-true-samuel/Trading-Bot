from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from bot.config import StrategyConfig
from bot.data import candles_to_dataframe
from bot.domain import (
    Candle,
    InvalidDomainValueError,
    MarketRules,
    PortfolioState,
    Side,
    Symbol,
    Timeframe,
)
from bot.domain.orders import Fill
from bot.strategy import (
    ExitReason,
    MarketView,
    SignalAction,
    TrendFollowingStrategy,
    atr,
    donchian_lower,
    donchian_upper,
    ema,
)

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")
_ETH = Symbol.parse("ETH/USDT")


def _make_trend_df(
    symbol: Symbol,
    *,
    count: int = 260,
    start_price: float = 100.0,
    step: float = 1.0,
    breakout_last: bool = False,
    breakdown_last: bool = False,
) -> pd.DataFrame:
    candles: list[Candle] = []
    for i in range(count):
        base = start_price + (step * i)
        if breakout_last and i == count - 1:
            base += 20.0
        if breakdown_last and i == count - 1:
            base -= 30.0
        c_open = max(1.0, base - 0.5)
        c_close = max(1.0, base)
        c_high = max(c_open, c_close) + 1.0
        c_low = max(0.5, min(c_open, c_close) - 1.0)
        candles.append(
            Candle(
                symbol=symbol,
                timeframe=Timeframe.H4,
                timestamp=_T0 + timedelta(hours=4 * i),
                open=Decimal(str(round(c_open, 4))),
                high=Decimal(str(round(c_high, 4))),
                low=Decimal(str(round(c_low, 4))),
                close=Decimal(str(round(c_close, 4))),
                volume=Decimal("100"),
            )
        )
    return candles_to_dataframe(candles)


def test_indicators_match_exact_definitions() -> None:
    s = pd.Series([10.0, 12.0, 14.0, 16.0, 18.0])
    ema3 = ema(s, period=3)
    assert pd.isna(ema3.iloc[0])
    assert pd.isna(ema3.iloc[1])
    # Recursive EMA(3) from index 0: 10 -> 11 -> 12.5
    assert ema3.iloc[2] == pytest.approx(12.5)

    high = pd.Series([12.0, 13.0, 15.0, 14.0])
    low = pd.Series([10.0, 11.0, 12.0, 10.0])
    close = pd.Series([11.0, 12.0, 14.0, 11.0])
    # TR: [2.0, max(2,2,0)=2.0, max(3,3,0)=3.0, max(4,0,4)=4.0]
    # Wilder ATR(2): seed=(2+2)/2=2.0 at idx 1; idx 2=(2*1+3)/2=2.5; idx 3=(2.5*1+4)/2=3.25
    atr2 = atr(high, low, close, period=2)
    assert pd.isna(atr2.iloc[0])
    assert atr2.iloc[1] == pytest.approx(2.0)
    assert atr2.iloc[2] == pytest.approx(2.5)
    assert atr2.iloc[3] == pytest.approx(3.25)

    # Donchian excludes current bar t
    dc_hi = donchian_upper(high, period=2)
    assert pd.isna(dc_hi.iloc[1])
    assert dc_hi.iloc[2] == pytest.approx(13.0)  # max(12, 13), excludes 15
    assert dc_hi.iloc[3] == pytest.approx(15.0)  # max(13, 15)

    dc_lo = donchian_lower(low, period=2)
    assert dc_lo.iloc[2] == pytest.approx(10.0)
    assert dc_lo.iloc[3] == pytest.approx(11.0)  # min(11, 12), excludes 10

    with pytest.raises(InvalidDomainValueError):
        ema(s, 0)
    with pytest.raises(InvalidDomainValueError):
        atr(high, low.iloc[:-1], close, 2)
    with pytest.raises(InvalidDomainValueError):
        atr(high, low, close, 0)
    with pytest.raises(InvalidDomainValueError):
        donchian_upper(high, 0)
    with pytest.raises(InvalidDomainValueError):
        donchian_lower(low, 0)
    empty_s = pd.Series(dtype="float64")
    assert atr(empty_s, empty_s, empty_s, 14).empty


def test_market_view_edge_cases_and_accessors() -> None:
    df = _make_trend_df(_BTC, count=5)
    ts = _T0 + timedelta(hours=16)
    view = MarketView.from_dataframe(_BTC, Timeframe.H4, df, ts)
    assert not view.is_empty
    assert len(view.open) == 5
    assert len(view.volume) == 5
    assert len(view.timestamps) == 5

    empty_view = MarketView.from_dataframe(_BTC, Timeframe.H4, df, _T0 - timedelta(hours=4))
    assert empty_view.is_empty
    assert empty_view.latest_bar_ts is None
    with pytest.raises(InvalidDomainValueError):
        _ = empty_view.latest_close

    with pytest.raises(InvalidDomainValueError, match="missing columns"):
        MarketView.from_dataframe(_BTC, Timeframe.H4, pd.DataFrame({"timestamp": [_T0]}), _T0)

    unsorted = df.iloc[::-1].copy()
    with pytest.raises(InvalidDomainValueError, match="monotonic"):
        MarketView.from_dataframe(_BTC, Timeframe.H4, unsorted, ts)

    dup = pd.concat([df, df.iloc[-1:]], ignore_index=True)
    with pytest.raises(InvalidDomainValueError, match="duplicate"):
        MarketView.from_dataframe(_BTC, Timeframe.H4, dup, ts)


def test_market_view_prevents_lookahead() -> None:
    full_df = _make_trend_df(_BTC, count=280, step=1.0, breakout_last=True)
    decision_ts = _T0 + timedelta(hours=4 * 259)
    truncated_df = full_df.iloc[:260].copy()

    view_from_full = MarketView.from_dataframe(_BTC, Timeframe.H4, full_df, decision_ts)
    view_from_trunc = MarketView.from_dataframe(_BTC, Timeframe.H4, truncated_df, decision_ts)

    assert view_from_full.bar_count == 260
    assert view_from_full.latest_bar_ts == decision_ts
    assert view_from_full.latest_close == view_from_trunc.latest_close

    strat = TrendFollowingStrategy(StrategyConfig())
    snap_full = strat.compute_indicators(view_from_full)
    snap_trunc = strat.compute_indicators(view_from_trunc)
    assert snap_full == snap_trunc


def test_strategy_entry_downtrend_filter_and_priority_ranking() -> None:
    strat = TrendFollowingStrategy(StrategyConfig())
    bar_ts = _T0 + timedelta(hours=4 * 259)
    portfolio = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0)

    # Uptrend breakout on both BTC and ETH; ETH has stronger normalized jump
    btc_df = _make_trend_df(_BTC, count=260, start_price=100.0, step=1.0, breakout_last=True)
    eth_df = _make_trend_df(_ETH, count=260, start_price=100.0, step=2.0, breakout_last=True)
    views = {
        _BTC: MarketView.from_dataframe(_BTC, Timeframe.H4, btc_df, bar_ts),
        _ETH: MarketView.from_dataframe(_ETH, Timeframe.H4, eth_df, bar_ts),
    }

    signals = strat.evaluate(views, portfolio, bar_ts)
    assert len(signals) == 2
    assert all(s.action is SignalAction.ENTER for s in signals)
    assert signals[0].priority_score >= signals[1].priority_score

    # Equal priority score tie-breaks lexicographically (BTC/USDT < ETH/USDT)
    eth_same_df = _make_trend_df(_ETH, count=260, start_price=100.0, step=1.0, breakout_last=True)
    tie_views = {
        _ETH: MarketView.from_dataframe(_ETH, Timeframe.H4, eth_same_df, bar_ts),
        _BTC: MarketView.from_dataframe(_BTC, Timeframe.H4, btc_df, bar_ts),
    }
    tie_signals = strat.evaluate(tie_views, portfolio, bar_ts)
    assert [s.symbol for s in tie_signals] == [_BTC, _ETH]

    # Downtrend (EMA50 <= EMA200) suppresses breakout entry
    down_df = _make_trend_df(_BTC, count=260, start_price=1000.0, step=-2.0, breakout_last=True)
    down_views = {_BTC: MarketView.from_dataframe(_BTC, Timeframe.H4, down_df, bar_ts)}
    assert strat.evaluate(down_views, portfolio, bar_ts) == []


def test_strategy_warmup_cooldown_missing_bar_and_exits() -> None:
    strat = TrendFollowingStrategy(StrategyConfig())
    bar_ts = _T0 + timedelta(hours=4 * 259)
    portfolio = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0)

    # Warmup < 250 produces no signal
    short_df = _make_trend_df(_BTC, count=200, step=1.0, breakout_last=True)
    short_views = {
        _BTC: MarketView.from_dataframe(
            _BTC, Timeframe.H4, short_df, _T0 + timedelta(hours=4 * 199)
        )
    }
    assert strat.evaluate(short_views, portfolio, _T0 + timedelta(hours=4 * 199)) == []

    # Open BTC position and verify TRAILING_STOP vs DONCHIAN_EXIT priority
    rules = MarketRules(_BTC, Decimal("0.0001"), Decimal("0.1"), Decimal("0.0001"), Decimal("10"))
    portfolio_open = portfolio.apply_fill(
        Fill("f1", "cid-1", _BTC, Side.BUY, Decimal("1"), Decimal("350"), Decimal("0"), "BTC", _T0),
        rules,
        initial_stop_price=Decimal("340"),
    )
    df_break = _make_trend_df(_BTC, count=260, step=1.0, breakdown_last=True)
    views_break = {_BTC: MarketView.from_dataframe(_BTC, Timeframe.H4, df_break, bar_ts)}
    sigs_stop = strat.evaluate(views_break, portfolio_open, bar_ts)
    assert len(sigs_stop) == 1
    assert sigs_stop[0].action is SignalAction.EXIT
    assert sigs_stop[0].exit_reason is ExitReason.TRAILING_STOP

    # With lower stop_price (below breakdown close), Donchian exit triggers
    portfolio_low_stop = portfolio.apply_fill(
        Fill("f2", "cid-2", _BTC, Side.BUY, Decimal("1"), Decimal("350"), Decimal("0"), "BTC", _T0),
        rules,
        initial_stop_price=Decimal("100"),
    )
    sigs_dc = strat.evaluate(views_break, portfolio_low_stop, bar_ts)
    assert len(sigs_dc) == 1
    assert sigs_dc[0].exit_reason is ExitReason.DONCHIAN_EXIT

    # Cooldown blocks re-entry until cooldown_until_bar_ts
    df_up = _make_trend_df(_BTC, count=260, step=1.0, breakout_last=True)
    views_up = {_BTC: MarketView.from_dataframe(_BTC, Timeframe.H4, df_up, bar_ts)}
    portfolio_cd = portfolio_low_stop.apply_fill(
        Fill(
            "f3",
            "cid-3",
            _BTC,
            Side.SELL,
            Decimal("1"),
            Decimal("350"),
            Decimal("0"),
            "USDT",
            bar_ts,
        ),
        rules,
        stop_exit_cooldown_until=bar_ts + timedelta(hours=12),
    )
    assert strat.evaluate(views_up, portfolio_cd, bar_ts) == []

    # Missing bar at next timestamp -> skipped safely
    assert strat.evaluate(views_up, portfolio, bar_ts + timedelta(hours=4)) == []
