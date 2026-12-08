"""Deterministic long-only Donchian + EMA trend-following strategy."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from bot.config import StrategyConfig
from bot.domain import PortfolioState, Symbol, ensure_utc
from bot.strategy.indicators import atr, donchian_lower, donchian_upper, ema
from bot.strategy.view import MarketView

_ZERO = Decimal("0")


class SignalAction(StrEnum):
    """Strategy decision action."""

    EXIT = "EXIT"
    ENTER = "ENTER"


class ExitReason(StrEnum):
    """Cause of an exit signal."""

    DONCHIAN_EXIT = "DONCHIAN_EXIT"
    TRAILING_STOP = "TRAILING_STOP"


@dataclass(frozen=True, slots=True)
class IndicatorSnapshot:
    """Latest closed-bar indicator values derived from a MarketView."""

    bar_ts: datetime
    close: Decimal
    ema_fast: Decimal
    ema_slow: Decimal
    atr14: Decimal
    donchian_entry_high: Decimal
    donchian_exit_low: Decimal


@dataclass(frozen=True, slots=True)
class TradeSignal:
    """Deterministic strategy signal emitted at a closed bar."""

    symbol: Symbol
    action: SignalAction
    bar_ts: datetime
    bar_close: Decimal
    atr14: Decimal
    priority_score: Decimal = _ZERO
    exit_reason: ExitReason | None = None


class TrendFollowingStrategy:
    """Long-only Donchian breakout strategy with EMA trend alignment."""

    def __init__(self, config: StrategyConfig) -> None:
        self._config = config

    def compute_indicators(self, view: MarketView) -> IndicatorSnapshot | None:
        """Compute latest bar indicators, or None if warmup/values are insufficient."""
        if view.bar_count < self._config.warmup_bars or view.latest_bar_ts is None:
            return None

        close_s = view.close
        high_s = view.high
        low_s = view.low

        ema_fast_s = ema(close_s, self._config.ema_fast_period)
        ema_slow_s = ema(close_s, self._config.ema_slow_period)
        atr_s = atr(high_s, low_s, close_s, self._config.atr_period)
        dc_high_s = donchian_upper(high_s, self._config.donchian_entry_period)
        dc_low_s = donchian_lower(low_s, self._config.donchian_exit_period)

        vals = (
            float(close_s.iloc[-1]),
            float(ema_fast_s.iloc[-1]),
            float(ema_slow_s.iloc[-1]),
            float(atr_s.iloc[-1]),
            float(dc_high_s.iloc[-1]),
            float(dc_low_s.iloc[-1]),
        )
        if any(math.isnan(v) or not math.isfinite(v) for v in vals):
            return None

        close_val, ema_fast_val, ema_slow_val, atr_val, dc_high_val, dc_low_val = vals
        return IndicatorSnapshot(
            bar_ts=view.latest_bar_ts,
            close=Decimal(str(close_val)),
            ema_fast=Decimal(str(ema_fast_val)),
            ema_slow=Decimal(str(ema_slow_val)),
            atr14=Decimal(str(atr_val)),
            donchian_entry_high=Decimal(str(dc_high_val)),
            donchian_exit_low=Decimal(str(dc_low_val)),
        )

    def evaluate(
        self,
        views: Mapping[Symbol, MarketView],
        portfolio: PortfolioState,
        bar_ts: datetime,
        *,
        snapshots: Mapping[Symbol, IndicatorSnapshot] | None = None,
    ) -> list[TradeSignal]:
        """Evaluate all symbols at bar_ts; exits first, then priority-ranked entries."""
        utc_bar_ts = ensure_utc(bar_ts)
        exits: list[TradeSignal] = []
        entries: list[TradeSignal] = []

        for symbol in sorted(views.keys()):
            view = views[symbol]
            # Missing bar at current bar_ts -> skip entries/bar-close eval for this symbol.
            if view.latest_bar_ts != utc_bar_ts:
                continue

            snap = (
                snapshots[symbol]
                if snapshots is not None and symbol in snapshots
                else self.compute_indicators(view)
            )
            if snap is None or snap.bar_ts != utc_bar_ts:
                continue

            position = portfolio.positions.get(symbol)
            if position is not None:
                if snap.close <= position.stop_price:
                    exits.append(
                        TradeSignal(
                            symbol=symbol,
                            action=SignalAction.EXIT,
                            bar_ts=utc_bar_ts,
                            bar_close=snap.close,
                            atr14=snap.atr14,
                            exit_reason=ExitReason.TRAILING_STOP,
                        )
                    )
                elif snap.close < snap.donchian_exit_low:
                    exits.append(
                        TradeSignal(
                            symbol=symbol,
                            action=SignalAction.EXIT,
                            bar_ts=utc_bar_ts,
                            bar_close=snap.close,
                            atr14=snap.atr14,
                            exit_reason=ExitReason.DONCHIAN_EXIT,
                        )
                    )
                continue

            # Entry path (flat position)
            cooldown_until = portfolio.cooldown_until_bar_ts.get(symbol)
            if cooldown_until is not None and utc_bar_ts < cooldown_until:
                continue

            if snap.atr14 <= _ZERO:
                continue

            if snap.close > snap.donchian_entry_high and snap.ema_fast > snap.ema_slow:
                priority = (snap.close - snap.ema_fast) / snap.atr14
                entries.append(
                    TradeSignal(
                        symbol=symbol,
                        action=SignalAction.ENTER,
                        bar_ts=utc_bar_ts,
                        bar_close=snap.close,
                        atr14=snap.atr14,
                        priority_score=priority,
                    )
                )

        # Deterministic ranking: highest priority_score first, lexicographical symbol tie-break.
        entries.sort(key=lambda sig: (-sig.priority_score, sig.symbol))
        return [*exits, *entries]
