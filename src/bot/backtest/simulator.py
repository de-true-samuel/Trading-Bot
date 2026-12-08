"""Event-driven backtest simulator sharing production Strategy, Risk, and Portfolio logic."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

import pandas as pd

from bot.backtest.metrics import (
    BacktestTrade,
    EquityPoint,
    PerformanceMetrics,
    compute_benchmark_50_50,
    compute_metrics,
)
from bot.config import BotConfig
from bot.domain import (
    Fill,
    MarketRules,
    PortfolioState,
    Side,
    Symbol,
    Timeframe,
    ensure_utc,
    floor_to_step,
)
from bot.risk import OrderProposal, RiskManager
from bot.strategy import (
    IndicatorSnapshot,
    MarketView,
    SignalAction,
    TrendFollowingStrategy,
    atr,
    donchian_lower,
    donchian_upper,
    ema,
)

_ZERO = Decimal("0")
_ONE = Decimal("1")
_BPS_DIVISOR = Decimal("10000")


@dataclass(frozen=True, slots=True)
class _BarRow:
    timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True, slots=True)
class _OpenTradeMeta:
    entry_ts: datetime
    entry_price: Decimal
    entry_bar_idx: int


@dataclass(frozen=True, slots=True)
class _PendingOrder:
    proposal: OrderProposal
    signal_bar_ts: datetime


@dataclass(frozen=True, slots=True)
class BacktestResult:
    """Complete simulation output including metrics, trades, and equity curve."""

    config_hash: str
    metrics: PerformanceMetrics
    trades: tuple[BacktestTrade, ...]
    equity_curve: tuple[EquityPoint, ...]
    open_entry_timestamps: Mapping[Symbol, datetime] = field(default_factory=dict)


def default_bybit_spot_rules(symbol: Symbol) -> MarketRules:
    """Return conservative baseline Bybit Spot rules when offline without live metadata."""
    if symbol.base == "BTC":
        return MarketRules(
            symbol=symbol,
            step_size=Decimal("0.000001"),
            tick_size=Decimal("0.1"),
            min_amount=Decimal("0.000048"),
            min_cost=Decimal("5"),
        )
    if symbol.base == "ETH":
        return MarketRules(
            symbol=symbol,
            step_size=Decimal("0.00001"),
            tick_size=Decimal("0.01"),
            min_amount=Decimal("0.0006"),
            min_cost=Decimal("5"),
        )
    return MarketRules(
        symbol=symbol,
        step_size=Decimal("0.0001"),
        tick_size=Decimal("0.01"),
        min_amount=Decimal("0.001"),
        min_cost=Decimal("5"),
    )


def _precompute_snapshots(
    df: pd.DataFrame,
    config: BotConfig,
) -> dict[datetime, IndicatorSnapshot]:
    """Precompute strictly causal closed-bar indicator snapshots for fast O(N) backtesting."""
    if len(df) < config.strategy.warmup_bars:
        return {}

    close_s = df["close"].astype("float64")
    high_s = df["high"].astype("float64")
    low_s = df["low"].astype("float64")

    ema_fast_s = ema(close_s, config.strategy.ema_fast_period)
    ema_slow_s = ema(close_s, config.strategy.ema_slow_period)
    atr_s = atr(high_s, low_s, close_s, config.strategy.atr_period)
    dc_high_s = donchian_upper(high_s, config.strategy.donchian_entry_period)
    dc_low_s = donchian_lower(low_s, config.strategy.donchian_exit_period)

    ts_list = [
        ts.to_pydatetime().astimezone(UTC) for ts in pd.to_datetime(df["timestamp"], utc=True)
    ]
    c_list = close_s.to_list()
    ef_list = ema_fast_s.to_list()
    es_list = ema_slow_s.to_list()
    atr_list = atr_s.to_list()
    dch_list = dc_high_s.to_list()
    dcl_list = dc_low_s.to_list()

    out: dict[datetime, IndicatorSnapshot] = {}
    start_idx = config.strategy.warmup_bars - 1
    for i in range(start_idx, len(df)):
        vals = (c_list[i], ef_list[i], es_list[i], atr_list[i], dch_list[i], dcl_list[i])
        if any(math.isnan(v) or not math.isfinite(v) for v in vals):
            continue
        out[ts_list[i]] = IndicatorSnapshot(
            bar_ts=ts_list[i],
            close=Decimal(str(vals[0])),
            ema_fast=Decimal(str(vals[1])),
            ema_slow=Decimal(str(vals[2])),
            atr14=Decimal(str(vals[3])),
            donchian_entry_high=Decimal(str(vals[4])),
            donchian_exit_low=Decimal(str(vals[5])),
        )
    return out


def _df_to_bar_map(df: pd.DataFrame) -> dict[datetime, _BarRow]:
    bars: dict[datetime, _BarRow] = {}
    ts_series = pd.to_datetime(df["timestamp"], utc=True)
    for row_ts, row in zip(ts_series, df.itertuples(index=False), strict=False):
        utc_ts = row_ts.to_pydatetime().astimezone(UTC)
        bars[utc_ts] = _BarRow(
            timestamp=utc_ts,
            open=Decimal(str(row.open)),
            high=Decimal(str(row.high)),
            low=Decimal(str(row.low)),
            close=Decimal(str(row.close)),
        )
    return bars


class BacktestSimulator:
    """Runs deterministic bar-by-bar simulation sharing Strategy, Risk, and Portfolio."""

    def __init__(
        self,
        config: BotConfig,
        *,
        market_rules: Mapping[Symbol, MarketRules] | None = None,
    ) -> None:
        self._config = config
        self._strategy = TrendFollowingStrategy(config.strategy)
        self._risk = RiskManager(config.risk)
        self._rules_override = dict(market_rules) if market_rules is not None else {}

    def _rules_for(self, symbol: Symbol) -> MarketRules:
        return self._rules_override.get(symbol, default_bybit_spot_rules(symbol))

    def run(
        self,
        candles_by_symbol: Mapping[Symbol, pd.DataFrame],
        *,
        start_ts: datetime | None = None,
        end_ts: datetime | None = None,
    ) -> BacktestResult:
        """Simulate the full portfolio across historical OHLCV dataframes."""
        if not candles_by_symbol:
            raise ValueError("candles_by_symbol cannot be empty")

        tf = Timeframe(self._config.strategy.timeframe)
        fee_rate = self._config.execution.backtest_fee_bps / _BPS_DIVISOR
        slippage_rate = self._config.execution.backtest_slippage_bps / _BPS_DIVISOR

        cleaned_dfs: dict[Symbol, pd.DataFrame] = {}
        bar_maps: dict[Symbol, dict[datetime, _BarRow]] = {}
        snapshots_by_sym: dict[Symbol, dict[datetime, IndicatorSnapshot]] = {}
        all_timestamps: set[datetime] = set()

        s_bound = ensure_utc(start_ts) if start_ts is not None else None
        e_bound = ensure_utc(end_ts) if end_ts is not None else None

        for sym, raw_df in sorted(candles_by_symbol.items()):
            df = raw_df.copy()
            df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
            df = (
                df.sort_values("timestamp")
                .drop_duplicates(subset=["timestamp"])
                .reset_index(drop=True)
            )
            if e_bound is not None:
                df = df.loc[df["timestamp"] <= e_bound].reset_index(drop=True)
            cleaned_dfs[sym] = df
            bar_maps[sym] = _df_to_bar_map(df)
            snapshots_by_sym[sym] = _precompute_snapshots(df, self._config)
            for ts in bar_maps[sym]:
                if s_bound is None or ts >= s_bound:
                    all_timestamps.add(ts)

        timeline = sorted(all_timestamps)
        if not timeline:
            raise ValueError("no bars available within specified backtest window")

        portfolio = PortfolioState.initial(
            self._config.backtest.initial_equity_usdt,
            as_of_utc=timeline[0],
        )
        pending_orders: list[_PendingOrder] = []
        open_meta: dict[Symbol, _OpenTradeMeta] = {}
        trades: list[BacktestTrade] = []
        equity_curve: list[EquityPoint] = []
        last_known_close: dict[Symbol, Decimal] = {}
        kill_switch_halted = False
        seq_counter = 0

        def next_fill_id() -> str:
            nonlocal seq_counter
            seq_counter += 1
            return f"bt-fill-{seq_counter}"

        def execute_proposal(
            proposal: OrderProposal,
            *,
            exec_price: Decimal,
            fill_ts: datetime,
            bar_idx: int,
            exit_reason_label: str | None = None,
            is_stop_exit: bool = False,
        ) -> None:
            nonlocal portfolio
            sym = proposal.symbol
            rules = self._rules_for(sym)
            if proposal.side is Side.BUY:
                # Guard against gap-up opens exceeding free cash
                qty = floor_to_step(
                    min(proposal.qty, portfolio.cash_usdt / exec_price),
                    rules.step_size,
                )
                if qty < rules.min_amount or qty * exec_price < rules.min_cost:
                    return
                fee_base = qty * fee_rate
                fill = Fill(
                    fill_id=next_fill_id(),
                    client_order_id=f"bt-cid-{seq_counter}",
                    symbol=sym,
                    side=Side.BUY,
                    qty=qty,
                    price=exec_price,
                    fee_amount=fee_base,
                    fee_asset=sym.base,
                    timestamp=fill_ts,
                )
                portfolio = portfolio.apply_fill(
                    fill,
                    rules,
                    initial_stop_price=proposal.initial_stop_price or _ZERO,
                )
                if sym in portfolio.positions:
                    open_meta[sym] = _OpenTradeMeta(
                        entry_ts=fill_ts,
                        entry_price=exec_price,
                        entry_bar_idx=bar_idx,
                    )
            else:
                pos = portfolio.positions.get(sym)
                if pos is None:
                    return
                sell_qty = min(proposal.qty, pos.qty)
                if sell_qty <= _ZERO:
                    return
                fee_quote = sell_qty * exec_price * fee_rate
                cooldown_until = (
                    fill_ts + (tf.duration * self._config.strategy.stop_cooldown_bars)
                    if is_stop_exit
                    else None
                )
                prev_cost = pos.total_cost_quote
                prev_fees = portfolio.cumulative_fees_quote_equiv
                fill = Fill(
                    fill_id=next_fill_id(),
                    client_order_id=f"bt-cid-{seq_counter}",
                    symbol=sym,
                    side=Side.SELL,
                    qty=sell_qty,
                    price=exec_price,
                    fee_amount=fee_quote,
                    fee_asset=sym.quote,
                    timestamp=fill_ts,
                )
                portfolio = portfolio.apply_fill(
                    fill,
                    rules,
                    stop_exit_cooldown_until=cooldown_until,
                )
                meta = open_meta.pop(sym, None)
                if meta is not None:
                    gross_pnl = (exec_price - meta.entry_price) * sell_qty
                    net_proceeds = (sell_qty * exec_price) - fee_quote
                    net_pnl = net_proceeds - prev_cost
                    total_trade_fees = (portfolio.cumulative_fees_quote_equiv - prev_fees) + (
                        prev_cost - (meta.entry_price * pos.qty)
                    )
                    ret_pct = (net_pnl / prev_cost) if prev_cost > _ZERO else _ZERO
                    trades.append(
                        BacktestTrade(
                            symbol=sym,
                            entry_ts=meta.entry_ts,
                            exit_ts=fill_ts,
                            entry_price=meta.entry_price,
                            exit_price=exec_price,
                            qty=sell_qty,
                            gross_pnl_usdt=gross_pnl,
                            fees_usdt=max(_ZERO, total_trade_fees),
                            net_pnl_usdt=net_pnl,
                            return_pct=ret_pct,
                            holding_bars=max(0, bar_idx - meta.entry_bar_idx),
                            exit_reason=exit_reason_label or "SIGNAL_EXIT",
                        )
                    )

        for bar_idx, bar_ts in enumerate(timeline):
            current_bars: dict[Symbol, _BarRow] = {}
            for sym, bmap in bar_maps.items():
                if bar_ts in bmap:
                    bar = bmap[bar_ts]
                    current_bars[sym] = bar
                    last_known_close[sym] = bar.close

            # Step A: Execute pending orders queued on bar[i-1] at bar[i].open
            if pending_orders:
                exits_pending = [po for po in pending_orders if po.proposal.side is Side.SELL]
                entries_pending = [po for po in pending_orders if po.proposal.side is Side.BUY]
                for po in exits_pending:
                    bar_opt = current_bars.get(po.proposal.symbol)
                    if bar_opt is None:
                        continue
                    fill_px = bar_opt.open * (_ONE - slippage_rate)
                    reason_lbl = (
                        po.proposal.exit_reason.value
                        if po.proposal.exit_reason is not None
                        else "SIGNAL_EXIT"
                    )
                    execute_proposal(
                        po.proposal,
                        exec_price=fill_px,
                        fill_ts=bar_ts,
                        bar_idx=bar_idx,
                        exit_reason_label=reason_lbl,
                        is_stop_exit=(reason_lbl == "TRAILING_STOP"),
                    )
                for po in entries_pending:
                    bar_opt = current_bars.get(po.proposal.symbol)
                    if bar_opt is None:
                        continue
                    fill_px = bar_opt.open * (_ONE + slippage_rate)
                    execute_proposal(
                        po.proposal,
                        exec_price=fill_px,
                        fill_ts=bar_ts,
                        bar_idx=bar_idx,
                    )
                pending_orders = []

            # Step B: Intrabar protective stop check (conservative: min(open, stop) * (1 - slip))
            for sym in sorted(portfolio.positions.keys()):
                bar_opt = current_bars.get(sym)
                if bar_opt is None:
                    continue
                pos = portfolio.positions[sym]
                if pos.stop_price > _ZERO and bar_opt.low <= pos.stop_price:
                    stop_fill_px = min(bar_opt.open, pos.stop_price) * (_ONE - slippage_rate)
                    rules = self._rules_for(sym)
                    sell_qty = floor_to_step(pos.qty, rules.step_size)
                    if sell_qty >= rules.min_amount:
                        execute_proposal(
                            OrderProposal(
                                symbol=sym,
                                side=Side.SELL,
                                qty=sell_qty,
                                reference_price=stop_fill_px,
                                notional_usdt=sell_qty * stop_fill_px,
                            ),
                            exec_price=stop_fill_px,
                            fill_ts=bar_ts,
                            bar_idx=bar_idx,
                            exit_reason_label="INTRABAR_STOP",
                            is_stop_exit=True,
                        )

            # Step C: Mark equity and evaluate circuit breakers at bar close
            mark_prices = dict(last_known_close)
            portfolio = portfolio.mark_equity(mark_prices, as_of_utc=bar_ts)
            cb_state = self._risk.evaluate_circuit_breakers(
                portfolio,
                mark_prices,
                as_of_utc=bar_ts,
            )
            if cb_state.kill_switch_triggered and not kill_switch_halted:
                kill_switch_halted = True
                for sym in sorted(portfolio.positions.keys()):
                    bar_opt = current_bars.get(sym)
                    if bar_opt is None:
                        continue
                    pos = portfolio.positions[sym]
                    rules = self._rules_for(sym)
                    sell_qty = floor_to_step(pos.qty, rules.step_size)
                    if sell_qty > _ZERO:
                        px = bar_opt.close * (_ONE - slippage_rate)
                        execute_proposal(
                            OrderProposal(
                                symbol=sym,
                                side=Side.SELL,
                                qty=sell_qty,
                                reference_price=px,
                                notional_usdt=sell_qty * px,
                            ),
                            exec_price=px,
                            fill_ts=bar_ts,
                            bar_idx=bar_idx,
                            exit_reason_label="KILL_SWITCH",
                            is_stop_exit=True,
                        )

            # Step D: Strategy evaluation & trailing stop updates at bar close
            if not kill_switch_halted:
                active_views: dict[Symbol, MarketView] = {}
                active_snaps: dict[Symbol, IndicatorSnapshot] = {}
                for sym, snap_map in snapshots_by_sym.items():
                    if bar_ts in snap_map and sym in current_bars:
                        snap = snap_map[bar_ts]
                        active_snaps[sym] = snap
                        active_views[sym] = MarketView.for_snapshot(
                            sym,
                            tf,
                            bar_ts,
                            snap.close,
                        )

                signals = self._strategy.evaluate(
                    active_views,
                    portfolio,
                    bar_ts,
                    snapshots=active_snaps,
                )

                exiting_symbols: set[Symbol] = set()
                reserved_usdt = _ZERO
                new_proposals: list[OrderProposal] = []

                for sig in signals:
                    rules = self._rules_for(sig.symbol)
                    if sig.action is SignalAction.EXIT:
                        pos_opt = portfolio.positions.get(sig.symbol)
                        if pos_opt is None:
                            continue
                        dec = self._risk.size_exit(sig, pos_opt, rules)
                        if dec.approved and dec.proposal is not None:
                            new_proposals.append(dec.proposal)
                            exiting_symbols.add(sig.symbol)
                    elif sig.action is SignalAction.ENTER:
                        dec = self._risk.size_entry(
                            sig,
                            portfolio,
                            rules,
                            mark_prices,
                            circuit_state=cb_state,
                            reserved_additional_usdt=reserved_usdt,
                        )
                        if dec.approved and dec.proposal is not None:
                            new_proposals.append(dec.proposal)
                            reserved_usdt += dec.proposal.notional_usdt

                # Update Chandelier trailing stop for surviving positions
                updated_positions = dict(portfolio.positions)
                for sym, pos in list(updated_positions.items()):
                    if sym in exiting_symbols:
                        continue
                    snap_opt = active_snaps.get(sym)
                    if snap_opt is not None:
                        updated_positions[sym] = self._risk.update_trailing_stop(
                            pos,
                            snap_opt.close,
                            snap_opt.atr14,
                        )
                if updated_positions != portfolio.positions:
                    from dataclasses import replace

                    portfolio = replace(portfolio, positions=updated_positions)

                if new_proposals:
                    if self._config.backtest.fill_on == "close":
                        for prop in new_proposals:
                            bar_opt = current_bars.get(prop.symbol)
                            if bar_opt is None:
                                continue
                            slip = (
                                _ONE + slippage_rate
                                if prop.side is Side.BUY
                                else _ONE - slippage_rate
                            )
                            close_reason_lbl = (
                                prop.exit_reason.value if prop.exit_reason is not None else None
                            )
                            execute_proposal(
                                prop,
                                exec_price=bar_opt.close * slip,
                                fill_ts=bar_ts,
                                bar_idx=bar_idx,
                                exit_reason_label=close_reason_lbl,
                                is_stop_exit=(close_reason_lbl == "TRAILING_STOP"),
                            )
                    else:
                        pending_orders.extend(
                            _PendingOrder(proposal=prop, signal_bar_ts=bar_ts)
                            for prop in new_proposals
                        )

            equity = portfolio.compute_equity(mark_prices)
            deployed = sum(
                (pos.qty * mark_prices[sym] for sym, pos in portfolio.positions.items()),
                start=_ZERO,
            )
            dd_pct = (
                (portfolio.equity_hwm - equity) / portfolio.equity_hwm
                if portfolio.equity_hwm > _ZERO
                else _ZERO
            )
            equity_curve.append(
                EquityPoint(
                    timestamp=bar_ts,
                    equity_usdt=equity,
                    cash_usdt=portfolio.cash_usdt,
                    deployed_usdt=deployed,
                    drawdown_pct=dd_pct,
                    open_positions=len(portfolio.positions),
                )
            )

        benchmark = compute_benchmark_50_50(cleaned_dfs, [pt.timestamp for pt in equity_curve])
        metrics = compute_metrics(
            equity_curve=equity_curve,
            trades=trades,
            initial_equity=self._config.backtest.initial_equity_usdt,
            total_fees_usdt=portfolio.cumulative_fees_quote_equiv,
            benchmark=benchmark,
        )
        return BacktestResult(
            config_hash=self._config.config_hash(),
            metrics=metrics,
            trades=tuple(trades),
            equity_curve=tuple(equity_curve),
            open_entry_timestamps={sym: meta.entry_ts for sym, meta in open_meta.items()},
        )
