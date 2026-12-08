"""Bar-aligned live/shadow runtime daemon with crash recovery and emergency guards."""

from __future__ import annotations

import signal
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import structlog

from bot.adapters.shadow_exchange import ShadowExchangePort
from bot.alerts import AlertSeverity, NotifierPort, RecordingNotifier
from bot.config import BotConfig
from bot.data import candles_to_dataframe, filter_closed_candles, validate_ohlcv_frame
from bot.domain import (
    MarketRules,
    PortfolioState,
    Side,
    Symbol,
    Timeframe,
    ensure_utc,
    quantize_qty,
)
from bot.execution import (
    FLAG_CONSECUTIVE_REJECTIONS,
    FLAG_KILL_SWITCH_ACTIVE,
    FLAG_RECONCILIATION_HALTED,
    ExchangePort,
    ExecutionEngine,
    ExecutionOutcome,
    compute_hard_stop_prices,
    flatten_all,
    reconcile_state,
)
from bot.risk import OrderProposal, RiskManager
from bot.runtime.lock import InstanceLock
from bot.storage import SqliteStateRepository
from bot.strategy import IndicatorSnapshot, MarketView, SignalAction, TrendFollowingStrategy

_ZERO = Decimal("0")
_FLAG_LAST_BAR_PREFIX = "last_processed_bar_ts:"
_logger = structlog.get_logger(__name__)


def latest_expected_closed_bar_open(
    now_utc: datetime,
    timeframe: Timeframe,
    *,
    grace_seconds: int = 5,
) -> datetime:
    """Return UTC open timestamp of the latest bar whose close + grace has elapsed."""
    now = ensure_utc(now_utc)
    tf_sec = timeframe.seconds
    latest_ready_close_epoch = int(now.timestamp()) - grace_seconds
    open_epoch = ((latest_ready_close_epoch // tf_sec) - 1) * tf_sec
    return datetime.fromtimestamp(open_epoch, tz=UTC)


def next_bar_wakeup_utc(
    now_utc: datetime,
    timeframe: Timeframe,
    *,
    grace_seconds: int = 5,
) -> datetime:
    """Return the next UTC timestamp when a bar close + grace becomes actionable."""
    latest_open = latest_expected_closed_bar_open(now_utc, timeframe, grace_seconds=grace_seconds)
    return latest_open + (timeframe.duration * 2) + timedelta(seconds=grace_seconds)


@dataclass(frozen=True, slots=True)
class BarCycleSummary:
    """Outcome summary for a single closed-bar evaluation cycle."""

    bar_ts: datetime
    signals_count: int
    orders_executed: int
    skipped_data_gap_symbols: tuple[Symbol, ...]
    kill_switch_triggered: bool
    halted: bool


class TradingDaemon:
    """Autonomous 4h bar-aligned trading daemon supporting shadow and live modes."""

    def __init__(
        self,
        *,
        config: BotConfig,
        exchange: ExchangePort,
        repo: SqliteStateRepository,
        notifier: NotifierPort | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] | None = None,
        run_id: str | None = None,
    ) -> None:
        self._config = config
        self._exchange = exchange
        self._repo = repo
        self._notifier: NotifierPort = notifier if notifier is not None else RecordingNotifier()
        self._sleep = sleep_fn
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self.run_id = run_id or f"{config.mode}-{uuid.uuid4().hex[:12]}"

        self._tf = Timeframe(config.strategy.timeframe)
        self._universe = [Symbol.parse(s) for s in config.exchange.universe]
        self._strategy = TrendFollowingStrategy(config.strategy)
        self._risk = RiskManager(config.risk)
        self._engine = ExecutionEngine(
            exchange=exchange,
            repo=repo,
            exec_config=config.execution,
            mode=config.mode,
            run_id=self.run_id,
            sleep_fn=sleep_fn,
            now_fn=self._now_fn,
        )
        self._lock = InstanceLock(config.storage.lock_file)
        self._portfolio: PortfolioState | None = None
        self._rules_by_symbol: dict[Symbol, MarketRules] = {}
        self._stop_requested = False
        self._warned_gap_bars: set[tuple[Symbol, datetime]] = set()
        self._exhausted_gap_bars: set[tuple[Symbol, datetime]] = set()
        self._warned_daily_pause_date: date | None = None

    def _warn_gap_once(
        self,
        symbol: Symbol,
        bar_ts: datetime,
        title: str,
        message: str,
    ) -> None:
        key = (symbol, bar_ts)
        if key in self._warned_gap_bars:
            return
        self._warned_gap_bars.add(key)
        self._notifier.notify(
            AlertSeverity.WARNING,
            title,
            message,
            context={"symbol": symbol.value, "bar_ts": bar_ts.isoformat()},
        )
        _logger.warning(
            "DATA_GAP",
            symbol=symbol.value,
            bar_ts=bar_ts.isoformat(),
            reason=f"{title}: {message}",
        )

    @property
    def portfolio(self) -> PortfolioState:
        """Return currently loaded PortfolioState."""
        if self._portfolio is None:
            raise RuntimeError("TradingDaemon.startup() must be called before accessing portfolio")
        return self._portfolio

    def request_stop(self) -> None:
        """Signal the daemon loop to exit cleanly after the current iteration."""
        self._stop_requested = True

    def _refresh_market_rules(self, *, force: bool = False) -> dict[Symbol, MarketRules]:
        all_markets = self._exchange.load_markets(force_refresh=force)
        self._rules_by_symbol = {
            sym: all_markets[sym] for sym in self._universe if sym in all_markets
        }
        return self._rules_by_symbol

    def _check_stablecoin_peg(self) -> bool:
        checker = getattr(self._exchange, "check_stablecoin_depeg", None)
        if checker is None:
            return True
        ok, reason = checker(max_depeg_pct=self._config.exchange.stablecoin_depeg_max_pct)
        if not ok:
            self._notifier.notify(
                AlertSeverity.CRITICAL,
                "Stablecoin depeg halt",
                reason or "USDT depeg threshold exceeded",
            )
            _logger.critical("stablecoin_depeg_halt", reason=reason)
        return bool(ok)

    def startup(self) -> None:
        """Acquire PID lock, load/initialize state, and reconcile against exchange."""
        self._lock.acquire()
        now_utc = ensure_utc(self._now_fn())
        self._repo.create_run(
            run_id=self.run_id,
            mode=self._config.mode,
            started_at=now_utc,
            config_hash=self._config.config_hash(),
        )
        loaded = self._repo.load_portfolio_state()
        if loaded is None:
            loaded = PortfolioState.initial(
                self._config.backtest.initial_equity_usdt,
                as_of_utc=now_utc,
            )
        self._portfolio = loaded

        if isinstance(self._exchange, ShadowExchangePort):
            active_orders = self._repo.list_active_orders()
            fills_by_cid = {
                ord_rec.client_order_id: self._repo.list_fills_for_order(ord_rec.client_order_id)
                for ord_rec in active_orders
            }
            self._exchange.sync_from_state(self._portfolio, active_orders, fills_by_cid)

        self._refresh_market_rules(force=True)

        rec = reconcile_state(
            exchange=self._exchange,
            repo=self._repo,
            portfolio=self._portfolio,
            rules_by_symbol=self._rules_by_symbol,
            quote_currency=self._config.exchange.quote_currency,
            now_utc=now_utc,
            run_id=self.run_id,
        )
        self._portfolio = rec.portfolio
        if rec.reconciled_orders or self._repo.load_portfolio_state() is None:
            marks = self._fetch_mark_prices(self._portfolio)
            self._repo.save_portfolio_state(
                self._portfolio,
                mark_prices=marks,
                as_of_utc=now_utc,
                run_id=self.run_id,
            )

        if not rec.clean:
            self._notifier.notify(
                AlertSeverity.CRITICAL,
                "Startup reconciliation mismatch",
                "; ".join(rec.mismatches),
                context={"run_id": self.run_id},
            )

        if self._repo.get_bool_flag(FLAG_KILL_SWITCH_ACTIVE):
            self._notifier.notify(
                AlertSeverity.CRITICAL,
                "Kill switch active",
                "Bot started with kill_switch_active=true; automated trading halted.",
                context={"run_id": self.run_id},
            )

    def shutdown(self, *, status: str = "STOPPED") -> None:
        """Finalize run record and release exclusive OS instance lock."""
        try:
            if self._repo.get_run(self.run_id) is not None:
                self._repo.finish_run(
                    self.run_id,
                    ended_at=ensure_utc(self._now_fn()),
                    status=status,
                )
        finally:
            self._lock.release()

    def _fetch_mark_prices(self, portfolio: PortfolioState) -> dict[Symbol, Decimal]:
        marks: dict[Symbol, Decimal] = {}
        for sym in portfolio.positions:
            marks[sym] = self._exchange.fetch_ticker(sym).last
        return marks

    def _is_halted(self) -> bool:
        return self._repo.get_bool_flag(FLAG_KILL_SWITCH_ACTIVE) or self._repo.get_bool_flag(
            FLAG_RECONCILIATION_HALTED
        )

    def process_bar(
        self,
        bar_ts: datetime,
        *,
        now_utc: datetime | None = None,
    ) -> BarCycleSummary:
        """Execute one full closed-bar evaluation, execution, trailing-stop, and save cycle."""
        utc_bar = ensure_utc(bar_ts)
        utc_now = ensure_utc(now_utc) if now_utc is not None else ensure_utc(self._now_fn())
        portfolio = self.portfolio

        if self._is_halted():
            _logger.warning("bar_skipped_halted", bar_ts=utc_bar.isoformat())
            self._notifier.ping_heartbeat()
            return BarCycleSummary(
                bar_ts=utc_bar,
                signals_count=0,
                orders_executed=0,
                skipped_data_gap_symbols=(),
                kill_switch_triggered=self._repo.get_bool_flag(FLAG_KILL_SWITCH_ACTIVE),
                halted=True,
            )

        self._refresh_market_rules(force=False)

        lookback_bars = self._config.strategy.warmup_bars + 20
        since_ms = int((utc_bar - (self._tf.duration * (lookback_bars - 1))).timestamp() * 1000)

        views: dict[Symbol, MarketView] = {}
        snapshots: dict[Symbol, IndicatorSnapshot] = {}
        mark_prices: dict[Symbol, Decimal] = {}
        gap_symbols: list[Symbol] = []
        entry_blocked_symbols: set[Symbol] = set()

        for sym in self._universe:
            try:
                raw_candles = self._exchange.fetch_ohlcv(
                    sym,
                    self._tf,
                    since_ms=since_ms,
                    limit=lookback_bars + 5,
                )
            except Exception as exc:
                gap_symbols.append(sym)
                entry_blocked_symbols.add(sym)
                self._warn_gap_once(sym, utc_bar, "Market data fetch failed", str(exc))
                continue

            closed = filter_closed_candles(
                raw_candles,
                self._tf,
                utc_now,
                grace_seconds=self._config.strategy.bar_close_grace_seconds,
            )
            df = candles_to_dataframe([c for c in closed if c.timestamp <= utc_bar])
            report = validate_ohlcv_frame(df, self._tf, allow_gaps=False)

            latest_ts = (
                df["timestamp"].iloc[-1].to_pydatetime().astimezone(UTC) if not df.empty else None
            )
            if latest_ts != utc_bar:
                gap_symbols.append(sym)
                entry_blocked_symbols.add(sym)
                self._warn_gap_once(
                    sym,
                    utc_bar,
                    "Stale or missing bar",
                    f"expected={utc_bar.isoformat()}, got={latest_ts}",
                )
                continue

            if not report.valid:
                entry_blocked_symbols.add(sym)
                if sym not in gap_symbols:
                    gap_symbols.append(sym)
                self._warn_gap_once(
                    sym,
                    utc_bar,
                    "OHLCV validation issue",
                    "; ".join(report.errors),
                )

            view = MarketView.from_dataframe(sym, self._tf, df, utc_bar)
            views[sym] = view
            mark_prices[sym] = view.latest_close
            snap = self._strategy.compute_indicators(view)
            if snap is not None:
                snapshots[sym] = snap

        for sym in portfolio.positions:
            if sym not in mark_prices:
                mark_prices[sym] = self._exchange.fetch_ticker(sym).last

        portfolio = portfolio.mark_equity(mark_prices, as_of_utc=utc_now)
        rej_count = int(self._repo.get_flag(FLAG_CONSECUTIVE_REJECTIONS) or "0")
        cb_state = self._risk.evaluate_circuit_breakers(
            portfolio,
            mark_prices,
            as_of_utc=utc_now,
            consecutive_rejections=rej_count,
        )

        if cb_state.kill_switch_triggered:
            flat_report = flatten_all(
                exchange=self._exchange,
                repo=self._repo,
                engine=self._engine,
                portfolio=portfolio,
                rules_by_symbol=self._rules_by_symbol,
                now_utc=utc_now,
                reason="MAX_DRAWDOWN_KILL_SWITCH",
            )
            self._portfolio = flat_report.portfolio
            self._repo.save_portfolio_state(
                self._portfolio,
                mark_prices=mark_prices,
                as_of_utc=utc_now,
                run_id=self.run_id,
            )
            self._notifier.notify(
                AlertSeverity.CRITICAL,
                "Max drawdown kill-switch triggered",
                cb_state.halted_reason or "flattened all positions",
                context={"run_id": self.run_id, "bar_ts": utc_bar.isoformat()},
            )
            self._notifier.ping_heartbeat()
            return BarCycleSummary(
                bar_ts=utc_bar,
                signals_count=0,
                orders_executed=len(flat_report.sell_outcomes),
                skipped_data_gap_symbols=tuple(gap_symbols),
                kill_switch_triggered=True,
                halted=True,
            )

        if cb_state.daily_entries_paused and self._warned_daily_pause_date != utc_now.date():
            self._warned_daily_pause_date = utc_now.date()
            self._notifier.notify(
                AlertSeverity.WARNING,
                "Daily loss pause active",
                cb_state.halted_reason or "daily entries paused",
            )

        peg_ok = self._check_stablecoin_peg()
        bar_close_ts = utc_bar + self._tf.duration
        fresh_for_entry = (utc_now - bar_close_ts) <= timedelta(
            minutes=self._config.execution.entry_freshness_minutes
        )

        signals = self._strategy.evaluate(views, portfolio, utc_bar, snapshots=snapshots)
        executed_count = 0
        exiting_symbols: set[Symbol] = set()
        reserved_additional = _ZERO

        for sig in signals:
            rules = self._rules_by_symbol.get(sig.symbol)
            if rules is None:
                continue

            if sig.action is SignalAction.EXIT:
                if self._config.execution.enable_exchange_hard_stop:
                    portfolio = self._engine.cancel_protective_stops(
                        sig.symbol,
                        portfolio=portfolio,
                        rules=rules,
                        now_utc=utc_now,
                    )
                pos = portfolio.positions.get(sig.symbol)
                if pos is None:
                    exiting_symbols.add(sig.symbol)
                    continue
                book = self._exchange.fetch_order_book(sig.symbol)
                dec = self._risk.size_exit(sig, pos, rules, reference_price=book.best_bid)
                if not dec.approved or dec.proposal is None:
                    continue
                cooldown_until = (
                    utc_bar + (self._tf.duration * self._config.strategy.stop_cooldown_bars)
                    if sig.exit_reason is not None and sig.exit_reason.value == "TRAILING_STOP"
                    else None
                )
                outcome = self._engine.execute_proposal(
                    dec.proposal,
                    rules,
                    portfolio,
                    bar_ts=utc_bar,
                    now_utc=utc_now,
                    book=book,
                    stop_exit_cooldown_until=cooldown_until,
                )
                portfolio = outcome.portfolio
                if outcome.submitted:
                    executed_count += 1
                if sig.symbol not in portfolio.positions:
                    exiting_symbols.add(sig.symbol)
                if outcome.order.filled_qty > _ZERO:
                    self._notifier.notify(
                        AlertSeverity.INFO,
                        f"Exit filled {sig.symbol.value}",
                        f"qty={outcome.order.filled_qty} avg={outcome.order.avg_fill_price} "
                        f"reason={sig.exit_reason}",
                    )
                elif outcome.needs_reconcile:
                    self._notifier.notify(
                        AlertSeverity.CRITICAL,
                        f"Exit needs reconciliation {sig.symbol.value}",
                        outcome.message or "unknown order state",
                    )

            elif sig.action is SignalAction.ENTER:
                if sig.symbol in entry_blocked_symbols:
                    continue
                if not cb_state.entries_allowed or not peg_ok or not fresh_for_entry:
                    continue
                last_flag = self._repo.get_flag(f"{_FLAG_LAST_BAR_PREFIX}{sig.symbol.value}")
                if last_flag == utc_bar.isoformat():
                    continue

                book = self._exchange.fetch_order_book(sig.symbol)
                dec = self._risk.size_entry(
                    sig,
                    portfolio,
                    rules,
                    mark_prices,
                    book=book,
                    circuit_state=cb_state,
                    reserved_additional_usdt=reserved_additional,
                )
                if not dec.approved or dec.proposal is None:
                    if dec.rejection_reason:
                        _logger.info(
                            "entry_skipped_by_risk",
                            symbol=sig.symbol.value,
                            reason=dec.rejection_reason,
                        )
                    continue

                outcome = self._engine.execute_proposal(
                    dec.proposal,
                    rules,
                    portfolio,
                    bar_ts=utc_bar,
                    now_utc=utc_now,
                    book=book,
                )
                portfolio = outcome.portfolio
                if outcome.submitted:
                    executed_count += 1
                if outcome.order.filled_qty > _ZERO:
                    self._notifier.notify(
                        AlertSeverity.INFO,
                        f"Entry filled {sig.symbol.value}",
                        f"qty={outcome.order.filled_qty} avg={outcome.order.avg_fill_price} "
                        f"shortfall_bps={outcome.implementation_shortfall_bps}",
                    )
                    if (
                        self._config.execution.enable_exchange_hard_stop
                        and sig.symbol in portfolio.positions
                    ):
                        open_pos = portfolio.positions[sig.symbol]
                        trig_px, lim_px = compute_hard_stop_prices(
                            entry_price=open_pos.avg_entry_price,
                            initial_stop_price=open_pos.stop_price,
                            rules=rules,
                            risk_mult=self._config.execution.hard_stop_risk_mult,
                            collar_pct=self._config.execution.hard_stop_limit_collar_pct,
                        )
                        self._engine.place_protective_stop(
                            symbol=sig.symbol,
                            qty=open_pos.qty,
                            trigger_price=trig_px,
                            limit_price=lim_px,
                            rules=rules,
                            bar_ts=utc_bar,
                            now_utc=utc_now,
                        )
                elif outcome.needs_reconcile:
                    self._notifier.notify(
                        AlertSeverity.CRITICAL,
                        f"Entry needs reconciliation {sig.symbol.value}",
                        outcome.message or "unknown order state",
                    )

        # Update Chandelier trailing stops for surviving positions
        updated_positions = dict(portfolio.positions)
        for sym, pos in list(updated_positions.items()):
            if sym in exiting_symbols:
                continue
            snap_opt = snapshots.get(sym)
            if snap_opt is not None:
                updated_positions[sym] = self._risk.update_trailing_stop(
                    pos,
                    snap_opt.close,
                    snap_opt.atr14,
                )
        if updated_positions != portfolio.positions:
            portfolio = replace(portfolio, positions=updated_positions)

        for sym in views:
            if sym not in entry_blocked_symbols:
                self._repo.set_flag(
                    f"{_FLAG_LAST_BAR_PREFIX}{sym.value}",
                    utc_bar.isoformat(),
                    updated_at=utc_now,
                )

        for sym in entry_blocked_symbols:
            if sym in views or not fresh_for_entry:
                self._exhausted_gap_bars.add((sym, utc_bar))

        self._portfolio = portfolio
        self._repo.save_portfolio_state(
            portfolio,
            mark_prices=mark_prices,
            as_of_utc=utc_now,
            run_id=self.run_id,
        )
        equity = portfolio.compute_equity(mark_prices)
        self._notifier.notify(
            AlertSeverity.INFO,
            "Bar cycle completed",
            f"bar={utc_bar.isoformat()} equity={equity:.2f} positions={len(portfolio.positions)}",
        )
        self._notifier.ping_heartbeat()

        return BarCycleSummary(
            bar_ts=utc_bar,
            signals_count=len(signals),
            orders_executed=executed_count,
            skipped_data_gap_symbols=tuple(gap_symbols),
            kill_switch_triggered=False,
            halted=self._is_halted(),
        )

    def check_intrabar_emergency(
        self,
        *,
        now_utc: datetime | None = None,
    ) -> list[ExecutionOutcome]:
        """Monitor live prices between bars and emergency-sell on >1.5x stop distance crash."""
        utc_now = ensure_utc(now_utc) if now_utc is not None else ensure_utc(self._now_fn())
        portfolio = self.portfolio
        if self._is_halted() or not portfolio.positions:
            return []

        outcomes: list[ExecutionOutcome] = []
        marks: dict[Symbol, Decimal] = {}
        for sym in sorted(portfolio.positions.keys()):
            pos = portfolio.positions.get(sym)
            rules = self._rules_by_symbol.get(sym)
            if pos is None or rules is None or pos.stop_price <= _ZERO:
                continue
            ticker = self._exchange.fetch_ticker(sym)
            marks[sym] = ticker.last

            stop_dist = max(pos.avg_entry_price - pos.stop_price, pos.stop_price * Decimal("0.02"))
            emergency_floor = max(_ZERO, pos.stop_price - (Decimal("0.5") * stop_dist))
            if ticker.last <= emergency_floor:
                if self._config.execution.enable_exchange_hard_stop:
                    portfolio = self._engine.cancel_protective_stops(
                        sym,
                        portfolio=portfolio,
                        rules=rules,
                        now_utc=utc_now,
                    )
                cur_pos = portfolio.positions.get(sym)
                if cur_pos is None:
                    continue
                sell_qty = quantize_qty(cur_pos.qty, rules)
                if sell_qty < rules.min_amount:
                    continue
                book = self._exchange.fetch_order_book(sym)
                if sell_qty * book.best_bid < rules.min_cost:
                    continue
                prop = OrderProposal(
                    symbol=sym,
                    side=Side.SELL,
                    qty=sell_qty,
                    reference_price=book.best_bid,
                    notional_usdt=sell_qty * book.best_bid,
                )
                outcome = self._engine.execute_proposal(
                    prop,
                    rules,
                    portfolio,
                    bar_ts=utc_now,
                    now_utc=utc_now,
                    book=book,
                    seq=98,
                    is_emergency=True,
                )
                portfolio = outcome.portfolio
                outcomes.append(outcome)
                self._notifier.notify(
                    AlertSeverity.CRITICAL,
                    f"Intrabar emergency stop {sym.value}",
                    f"last={ticker.last} <= floor={emergency_floor}",
                )

        if outcomes:
            self._portfolio = portfolio
            self._repo.save_portfolio_state(
                portfolio,
                mark_prices=marks,
                as_of_utc=utc_now,
                run_id=self.run_id,
            )
        return outcomes

    def _has_unprocessed_symbol(self, bar_ts: datetime) -> bool:
        iso = bar_ts.isoformat()
        return any(
            self._repo.get_flag(f"{_FLAG_LAST_BAR_PREFIX}{sym.value}") != iso
            and (sym, bar_ts) not in self._exhausted_gap_bars
            for sym in self._universe
        )

    def run(self, *, max_cycles: int | None = None) -> None:
        """Run the bar-aligned daemon loop until stopped or max_cycles reached."""

        def _handle_sig(_signum: int, _frame: Any) -> None:
            self.request_stop()

        prev_int = signal.getsignal(signal.SIGINT)
        prev_term = signal.getsignal(signal.SIGTERM)
        try:
            signal.signal(signal.SIGINT, _handle_sig)
            signal.signal(signal.SIGTERM, _handle_sig)
        except ValueError:
            pass  # non-main thread in tests

        self.startup()
        cycles = 0
        try:
            while not self._stop_requested:
                now = ensure_utc(self._now_fn())
                latest_bar = latest_expected_closed_bar_open(
                    now,
                    self._tf,
                    grace_seconds=self._config.strategy.bar_close_grace_seconds,
                )
                if self._has_unprocessed_symbol(latest_bar):
                    self.process_bar(latest_bar, now_utc=now)
                    cycles += 1
                    if max_cycles is not None and cycles >= max_cycles:
                        break
                else:
                    self.check_intrabar_emergency(now_utc=now)
                    self._notifier.ping_heartbeat()

                if self._stop_requested or (max_cycles is not None and cycles >= max_cycles):
                    break

                next_wake = next_bar_wakeup_utc(
                    now,
                    self._tf,
                    grace_seconds=self._config.strategy.bar_close_grace_seconds,
                )
                secs_to_bar = max(0.0, (next_wake - now).total_seconds())
                sleep_secs = min(
                    float(self._config.observability.heartbeat_interval_seconds),
                    secs_to_bar,
                )
                if sleep_secs > 0:
                    self._sleep(sleep_secs)
        finally:
            self.shutdown(status="STOPPED")
            try:
                signal.signal(signal.SIGINT, prev_int)
                signal.signal(signal.SIGTERM, prev_term)
            except ValueError:
                pass
