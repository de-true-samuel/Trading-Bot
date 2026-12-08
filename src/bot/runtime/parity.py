"""Shadow-vs-Backtest parity audit for Phase 7 burn-in acceptance."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd

from bot.backtest import BacktestSimulator
from bot.config import BotConfig
from bot.domain import OrderStatus, OrderType, Side, Symbol, Timeframe, ensure_utc
from bot.execution import FLAG_KILL_SWITCH_ACTIVE, FLAG_RECONCILIATION_HALTED
from bot.runtime.runner import latest_expected_closed_bar_open
from bot.storage import SqliteStateRepository

_ZERO = Decimal("0")
_TEN_THOUSAND = Decimal("10000")


@dataclass(frozen=True, slots=True)
class ParityEventKey:
    """Canonical trade signal identity used to compare Shadow vs. Backtest."""

    symbol: Symbol
    bar_ts: datetime
    side: Side


@dataclass(frozen=True, slots=True)
class ShadowSlippageSample:
    """Slippage measurement for a single Shadow execution against bar close."""

    client_order_id: str
    symbol: Symbol
    bar_ts: datetime
    side: Side
    bar_close_price: Decimal
    avg_fill_price: Decimal
    slippage_bps: Decimal


@dataclass(frozen=True, slots=True)
class ParityAuditReport:
    """Complete Phase 7 Shadow-vs-Backtest parity and slippage report."""

    window_start: datetime
    window_end: datetime
    shadow_event_count: int
    backtest_event_count: int
    signal_parity_pct: float
    missing_in_shadow: tuple[ParityEventKey, ...]
    extra_in_shadow: tuple[ParityEventKey, ...]
    slippage_samples: tuple[ShadowSlippageSample, ...]
    avg_slippage_bps: Decimal
    max_allowed_slippage_bps: Decimal
    slippage_within_budget: bool
    unclean_order_ids: tuple[str, ...]
    reconciliation_halted: bool
    kill_switch_active: bool
    passed: bool
    failures: tuple[str, ...]


def _lookup_bar_close(
    df: pd.DataFrame,
    bar_ts: datetime,
) -> Decimal | None:
    if df.empty:
        return None
    ts_col = pd.to_datetime(df["timestamp"], utc=True)
    matched = df.loc[ts_col == bar_ts, "close"]
    if matched.empty:
        return None
    return Decimal(str(matched.iloc[0]))


def audit_shadow_parity(
    *,
    config: BotConfig,
    repo: SqliteStateRepository,
    candles_by_symbol: Mapping[Symbol, pd.DataFrame],
    start_ts: datetime | None = None,
    end_ts: datetime | None = None,
) -> ParityAuditReport:
    """Compare persisted Shadow orders/slippage against a fresh BacktestSimulator run."""
    snapshots = repo.list_equity_snapshots()
    all_orders = repo.list_all_orders()
    tf = Timeframe(config.strategy.timeframe)
    grace = config.strategy.bar_close_grace_seconds

    if start_ts is not None:
        w_start = ensure_utc(start_ts)
    elif snapshots:
        w_start = latest_expected_closed_bar_open(snapshots[0].ts, tf, grace_seconds=grace)
    elif all_orders:
        w_start = min(o.bar_ts for o in all_orders)
    else:
        raise ValueError("cannot determine parity window: no equity snapshots or orders in DB")

    if end_ts is not None:
        w_end = ensure_utc(end_ts)
    elif snapshots:
        w_end = latest_expected_closed_bar_open(snapshots[-1].ts, tf, grace_seconds=grace)
    elif all_orders:
        w_end = max(o.bar_ts for o in all_orders)
    else:
        raise ValueError("cannot determine parity window: no equity snapshots or orders in DB")

    if all_orders:
        w_start = min(w_start, min(o.bar_ts for o in all_orders)) if start_ts is None else w_start
        w_end = max(w_end, max(o.bar_ts for o in all_orders)) if end_ts is None else w_end

    if w_end < w_start:
        raise ValueError(f"end_ts ({w_end}) cannot precede start_ts ({w_start})")

    # Align backtest window to actual bar timestamps spanned by shadow orders/snapshots
    shadow_orders = [
        o
        for o in all_orders
        if w_start <= o.bar_ts <= w_end and o.order_type is not OrderType.STOP_LIMIT
    ]
    unclean_ids = tuple(
        o.client_order_id
        for o in all_orders
        if o.status in {OrderStatus.UNKNOWN_NEEDS_RECONCILE, OrderStatus.REJECTED}
        and w_start <= o.created_at <= w_end
    )

    shadow_keys: set[ParityEventKey] = set()
    slippage_samples: list[ShadowSlippageSample] = []

    for ord_rec in shadow_orders:
        if ord_rec.filled_qty <= _ZERO or ord_rec.avg_fill_price is None:
            continue
        shadow_keys.add(
            ParityEventKey(symbol=ord_rec.symbol, bar_ts=ord_rec.bar_ts, side=ord_rec.side)
        )
        sym_df = candles_by_symbol.get(ord_rec.symbol)
        if sym_df is not None:
            bar_close = _lookup_bar_close(sym_df, ord_rec.bar_ts)
            if bar_close is not None and bar_close > _ZERO:
                if ord_rec.side is Side.BUY:
                    slip = ((ord_rec.avg_fill_price - bar_close) / bar_close) * _TEN_THOUSAND
                else:
                    slip = ((bar_close - ord_rec.avg_fill_price) / bar_close) * _TEN_THOUSAND
                slippage_samples.append(
                    ShadowSlippageSample(
                        client_order_id=ord_rec.client_order_id,
                        symbol=ord_rec.symbol,
                        bar_ts=ord_rec.bar_ts,
                        side=ord_rec.side,
                        bar_close_price=bar_close,
                        avg_fill_price=ord_rec.avg_fill_price,
                        slippage_bps=slip,
                    )
                )

    # Run BacktestSimulator with fill_on="close" over the exact burn-in candle window
    # (pre-w_start candles remain in candles_by_symbol for indicator warmup).
    bt_cfg = config.model_copy(
        update={
            "mode": "backtest",
            "backtest": config.backtest.model_copy(update={"fill_on": "close"}),
        }
    )
    bt_result = BacktestSimulator(bt_cfg).run(
        candles_by_symbol,
        start_ts=w_start,
        end_ts=w_end,
    )

    backtest_keys: set[ParityEventKey] = set()
    for tr in bt_result.trades:
        if w_start <= tr.entry_ts <= w_end:
            backtest_keys.add(ParityEventKey(symbol=tr.symbol, bar_ts=tr.entry_ts, side=Side.BUY))
        if w_start <= tr.exit_ts <= w_end:
            backtest_keys.add(ParityEventKey(symbol=tr.symbol, bar_ts=tr.exit_ts, side=Side.SELL))
    for sym, entry_ts in bt_result.open_entry_timestamps.items():
        if w_start <= entry_ts <= w_end:
            backtest_keys.add(ParityEventKey(symbol=sym, bar_ts=entry_ts, side=Side.BUY))

    missing_in_shadow = tuple(
        sorted(backtest_keys - shadow_keys, key=lambda k: (k.bar_ts, k.symbol.value, k.side.value))
    )
    extra_in_shadow = tuple(
        sorted(shadow_keys - backtest_keys, key=lambda k: (k.bar_ts, k.symbol.value, k.side.value))
    )

    union_count = len(backtest_keys | shadow_keys)
    matched_count = len(backtest_keys & shadow_keys)
    parity_pct = (matched_count / union_count) if union_count > 0 else 1.0

    avg_slip = (
        sum((s.slippage_bps for s in slippage_samples), start=_ZERO)
        / Decimal(len(slippage_samples))
        if slippage_samples
        else _ZERO
    )
    max_allowed_slip = config.execution.backtest_slippage_bps * Decimal("2")
    slip_ok = avg_slip <= max_allowed_slip

    rec_halted = repo.get_bool_flag(FLAG_RECONCILIATION_HALTED)
    kill_active = repo.get_bool_flag(FLAG_KILL_SWITCH_ACTIVE)

    failures: list[str] = []
    if missing_in_shadow:
        failures.append(f"missing_in_shadow={len(missing_in_shadow)}")
    if extra_in_shadow:
        failures.append(f"extra_in_shadow={len(extra_in_shadow)}")
    if not slip_ok:
        failures.append(f"avg_slippage_bps={avg_slip:.2f} > limit={max_allowed_slip:.2f}")
    if unclean_ids:
        failures.append(f"unclean_orders={len(unclean_ids)}")
    if rec_halted:
        failures.append("reconciliation_halted=true")

    return ParityAuditReport(
        window_start=w_start,
        window_end=w_end,
        shadow_event_count=len(shadow_keys),
        backtest_event_count=len(backtest_keys),
        signal_parity_pct=parity_pct,
        missing_in_shadow=missing_in_shadow,
        extra_in_shadow=extra_in_shadow,
        slippage_samples=tuple(slippage_samples),
        avg_slippage_bps=avg_slip,
        max_allowed_slippage_bps=max_allowed_slip,
        slippage_within_budget=slip_ok,
        unclean_order_ids=unclean_ids,
        reconciliation_halted=rec_halted,
        kill_switch_active=kill_active,
        passed=len(failures) == 0,
        failures=tuple(failures),
    )


def format_parity_markdown(report: ParityAuditReport) -> str:
    """Format a human-readable Markdown Shadow-vs-Backtest parity report."""
    status = "PASS" if report.passed else "FAIL"
    lines = [
        "# Shadow-vs-Backtest Parity Report",
        "",
        f"- **Status:** **{status}**",
        (
            f"- **Window (UTC):** `{report.window_start.isoformat()}` "
            f"-> `{report.window_end.isoformat()}`"
        ),
        f"- **Shadow Signal Events:** {report.shadow_event_count}",
        f"- **Backtest Signal Events:** {report.backtest_event_count}",
        f"- **Signal Parity:** {report.signal_parity_pct:.2%}",
        (
            f"- **Average Slippage:** {report.avg_slippage_bps:.2f} bps "
            f"(budget <= {report.max_allowed_slippage_bps:.2f} bps, "
            f"within_budget={report.slippage_within_budget})"
        ),
        f"- **Reconciliation Halted:** {report.reconciliation_halted}",
        f"- **Kill Switch Active:** {report.kill_switch_active}",
        f"- **Unclean Orders (Rejected/Unknown):** {len(report.unclean_order_ids)}",
    ]
    if report.failures:
        lines.extend(["", "## Failures", ""])
        for f in report.failures:
            lines.append(f"- {f}")
    if report.missing_in_shadow:
        lines.extend(["", "## Missing in Shadow", ""])
        for k in report.missing_in_shadow:
            lines.append(f"- `{k.bar_ts.isoformat()}` {k.symbol.value} {k.side.value}")
    if report.extra_in_shadow:
        lines.extend(["", "## Extra in Shadow", ""])
        for k in report.extra_in_shadow:
            lines.append(f"- `{k.bar_ts.isoformat()}` {k.symbol.value} {k.side.value}")
    return "\n".join(lines) + "\n"


def write_parity_artifacts(report: ParityAuditReport, out_dir: Path) -> Path:
    """Persist parity.json and parity.md to out_dir."""
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "passed": report.passed,
        "window_start": report.window_start.isoformat(),
        "window_end": report.window_end.isoformat(),
        "shadow_event_count": report.shadow_event_count,
        "backtest_event_count": report.backtest_event_count,
        "signal_parity_pct": round(report.signal_parity_pct, 6),
        "avg_slippage_bps": str(round(report.avg_slippage_bps, 4)),
        "max_allowed_slippage_bps": str(round(report.max_allowed_slippage_bps, 4)),
        "slippage_within_budget": report.slippage_within_budget,
        "reconciliation_halted": report.reconciliation_halted,
        "kill_switch_active": report.kill_switch_active,
        "unclean_order_ids": list(report.unclean_order_ids),
        "missing_in_shadow": [
            {"symbol": k.symbol.value, "bar_ts": k.bar_ts.isoformat(), "side": k.side.value}
            for k in report.missing_in_shadow
        ],
        "extra_in_shadow": [
            {"symbol": k.symbol.value, "bar_ts": k.bar_ts.isoformat(), "side": k.side.value}
            for k in report.extra_in_shadow
        ],
        "failures": list(report.failures),
    }
    (out_dir / "parity.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    (out_dir / "parity.md").write_text(
        format_parity_markdown(report),
        encoding="utf-8",
    )
    return out_dir
