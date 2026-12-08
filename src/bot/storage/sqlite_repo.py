"""ACID SQLite persistence repository using WAL mode for OMS and portfolio state."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from bot.domain import (
    ACTIVE_ORDER_STATUSES,
    DustBalance,
    Fill,
    Order,
    OrderStatus,
    OrderType,
    PortfolioState,
    Position,
    Side,
    Symbol,
    TimeInForce,
    ensure_utc,
)
from bot.storage.migrations import apply_migrations


@dataclass(frozen=True, slots=True)
class EquitySnapshotRow:
    """Persisted equity snapshot row."""

    ts: datetime
    total_equity_usdt: Decimal
    cash_usdt: Decimal
    reserved_usdt: Decimal
    hwm_usdt: Decimal
    daily_start_equity_usdt: Decimal
    daily_start_date: date | None
    realized_pnl_usdt: Decimal
    cumulative_fees_usdt: Decimal
    drawdown_pct: Decimal


@dataclass(frozen=True, slots=True)
class RunRecord:
    """Persisted bot execution run metadata."""

    run_id: str
    mode: str
    started_at: datetime
    ended_at: datetime | None
    config_hash: str
    status: str


class SqliteStateRepository:
    """WAL-enabled SQLite repository with BEGIN IMMEDIATE transactions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            db_path,
            isolation_level=None,  # explicit BEGIN IMMEDIATE control
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        apply_migrations(self._conn)
        self._in_tx = False

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self._conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Execute a block inside an ACID BEGIN IMMEDIATE transaction."""
        if self._in_tx:
            yield
            return
        self._conn.execute("BEGIN IMMEDIATE")
        self._in_tx = True
        try:
            yield
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")
        finally:
            self._in_tx = False

    # --- Runs ---

    def create_run(
        self,
        *,
        run_id: str,
        mode: str,
        started_at: datetime,
        config_hash: str,
        status: str = "RUNNING",
    ) -> None:
        """Insert a new run provenance row."""
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO runs (run_id, mode, started_at, ended_at, config_hash, status)
                VALUES (?, ?, ?, NULL, ?, ?)
                """,
                (run_id, mode, ensure_utc(started_at).isoformat(), config_hash, status),
            )

    def finish_run(self, run_id: str, *, ended_at: datetime, status: str) -> None:
        """Mark a run finished with terminal status."""
        with self.transaction():
            self._conn.execute(
                "UPDATE runs SET ended_at = ?, status = ? WHERE run_id = ?",
                (ensure_utc(ended_at).isoformat(), status, run_id),
            )

    def get_run(self, run_id: str) -> RunRecord | None:
        """Fetch a run record by run_id."""
        row = self._conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        return RunRecord(
            run_id=str(row["run_id"]),
            mode=str(row["mode"]),
            started_at=datetime.fromisoformat(str(row["started_at"])).astimezone(UTC),
            ended_at=(
                datetime.fromisoformat(str(row["ended_at"])).astimezone(UTC)
                if row["ended_at"] is not None
                else None
            ),
            config_hash=str(row["config_hash"]),
            status=str(row["status"]),
        )

    # --- Orders & Fills ---

    def upsert_order(self, order: Order, *, run_id: str | None = None) -> None:
        """Persist or update an Order atomically."""
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO orders (
                    client_order_id, run_id, exchange_order_id, symbol, side,
                    order_type, time_in_force, qty, limit_price, stop_price, filled_qty,
                    avg_fill_price, status, bar_ts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(client_order_id) DO UPDATE SET
                    exchange_order_id = COALESCE(excluded.exchange_order_id, exchange_order_id),
                    filled_qty = excluded.filled_qty,
                    avg_fill_price = excluded.avg_fill_price,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (
                    order.client_order_id,
                    run_id,
                    order.exchange_order_id,
                    order.symbol.value,
                    order.side.value,
                    order.order_type.value,
                    order.time_in_force.value,
                    str(order.qty),
                    str(order.limit_price) if order.limit_price is not None else None,
                    str(order.stop_price) if order.stop_price is not None else None,
                    str(order.filled_qty),
                    str(order.avg_fill_price) if order.avg_fill_price is not None else None,
                    order.status.value,
                    order.bar_ts.isoformat(),
                    order.created_at.isoformat(),
                    order.updated_at.isoformat(),
                ),
            )

    def record_fill(self, fill: Fill) -> bool:
        """Insert a Fill idempotently; return True if newly inserted, False if duplicate."""
        with self.transaction():
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO fills (
                    fill_id, client_order_id, symbol, side, qty, price, fee_amount, fee_asset, ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fill.fill_id,
                    fill.client_order_id,
                    fill.symbol.value,
                    fill.side.value,
                    str(fill.qty),
                    str(fill.price),
                    str(fill.fee_amount),
                    fill.fee_asset,
                    fill.timestamp.isoformat(),
                ),
            )
            return cur.rowcount > 0

    def _row_to_fill(self, row: sqlite3.Row) -> Fill:
        return Fill(
            fill_id=str(row["fill_id"]),
            client_order_id=str(row["client_order_id"]),
            symbol=Symbol.parse(str(row["symbol"])),
            side=Side(str(row["side"])),
            qty=Decimal(str(row["qty"])),
            price=Decimal(str(row["price"])),
            fee_amount=Decimal(str(row["fee_amount"])),
            fee_asset=str(row["fee_asset"]),
            timestamp=datetime.fromisoformat(str(row["ts"])).astimezone(UTC),
        )

    def list_fills_for_order(self, client_order_id: str) -> list[Fill]:
        """Return all persisted fills for a given client_order_id ordered by timestamp."""
        rows = self._conn.execute(
            "SELECT * FROM fills WHERE client_order_id = ? ORDER BY ts ASC, fill_id ASC",
            (client_order_id,),
        ).fetchall()
        return [self._row_to_fill(r) for r in rows]

    def list_all_fills(self) -> list[Fill]:
        """Return all fills ordered chronologically."""
        rows = self._conn.execute("SELECT * FROM fills ORDER BY ts ASC, fill_id ASC").fetchall()
        return [self._row_to_fill(r) for r in rows]

    def _row_to_order(self, row: sqlite3.Row) -> Order:
        cid = str(row["client_order_id"])
        fill_rows = self._conn.execute(
            "SELECT fill_id FROM fills WHERE client_order_id = ?",
            (cid,),
        ).fetchall()
        fill_ids = frozenset(str(fr["fill_id"]) for fr in fill_rows)
        return Order(
            client_order_id=cid,
            symbol=Symbol.parse(str(row["symbol"])),
            side=Side(str(row["side"])),
            order_type=OrderType(str(row["order_type"])),
            time_in_force=TimeInForce(str(row["time_in_force"])),
            qty=Decimal(str(row["qty"])),
            limit_price=(
                Decimal(str(row["limit_price"])) if row["limit_price"] is not None else None
            ),
            stop_price=(Decimal(str(row["stop_price"])) if row["stop_price"] is not None else None),
            bar_ts=datetime.fromisoformat(str(row["bar_ts"])).astimezone(UTC),
            created_at=datetime.fromisoformat(str(row["created_at"])).astimezone(UTC),
            updated_at=datetime.fromisoformat(str(row["updated_at"])).astimezone(UTC),
            status=OrderStatus(str(row["status"])),
            exchange_order_id=(
                str(row["exchange_order_id"]) if row["exchange_order_id"] is not None else None
            ),
            filled_qty=Decimal(str(row["filled_qty"])),
            avg_fill_price=(
                Decimal(str(row["avg_fill_price"])) if row["avg_fill_price"] is not None else None
            ),
            applied_fill_ids=fill_ids,
        )

    def get_order(self, client_order_id: str) -> Order | None:
        """Fetch an Order by client_order_id."""
        row = self._conn.execute(
            "SELECT * FROM orders WHERE client_order_id = ?",
            (client_order_id,),
        ).fetchone()
        return self._row_to_order(row) if row is not None else None

    def list_active_orders(self) -> list[Order]:
        """Return all non-terminal orders requiring monitoring or reconciliation."""
        placeholders = ",".join("?" for _ in ACTIVE_ORDER_STATUSES)
        statuses = [s.value for s in sorted(ACTIVE_ORDER_STATUSES)]
        rows = self._conn.execute(
            f"SELECT * FROM orders WHERE status IN ({placeholders}) ORDER BY created_at ASC",
            statuses,
        ).fetchall()
        return [self._row_to_order(r) for r in rows]

    def list_all_orders(self) -> list[Order]:
        """Return all persisted orders sorted by created_at."""
        rows = self._conn.execute("SELECT * FROM orders ORDER BY created_at ASC").fetchall()
        return [self._row_to_order(r) for r in rows]

    # --- Portfolio, Positions, Dust, Cooldowns, Equity ---

    def save_portfolio_state(
        self,
        portfolio: PortfolioState,
        *,
        mark_prices: Mapping[Symbol, Decimal],
        as_of_utc: datetime,
        run_id: str | None = None,
    ) -> None:
        """Persist current positions, dust, cooldowns, and latest equity snapshot atomically."""
        utc_ts = ensure_utc(as_of_utc)
        equity = portfolio.compute_equity(mark_prices)
        dd_pct = (
            (portfolio.equity_hwm - equity) / portfolio.equity_hwm
            if portfolio.equity_hwm > Decimal("0")
            else Decimal("0")
        )
        with self.transaction():
            self._conn.execute("DELETE FROM positions")
            for sym, pos in portfolio.positions.items():
                self._conn.execute(
                    """
                    INSERT INTO positions (
                        symbol, qty, avg_entry_price, stop_price,
                        highest_close, opened_at, total_cost_quote
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sym.value,
                        str(pos.qty),
                        str(pos.avg_entry_price),
                        str(pos.stop_price),
                        str(pos.highest_close),
                        pos.opened_at.isoformat(),
                        str(pos.total_cost_quote),
                    ),
                )

            self._conn.execute("DELETE FROM dust_balances")
            for sym, dust_bal in portfolio.dust.items():
                self._conn.execute(
                    """
                    INSERT INTO dust_balances (symbol, asset, qty, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (sym.value, dust_bal.asset, str(dust_bal.qty), dust_bal.updated_at.isoformat()),
                )

            self._conn.execute("DELETE FROM cooldowns")
            for sym, until_ts in portfolio.cooldown_until_bar_ts.items():
                self._conn.execute(
                    "INSERT INTO cooldowns (symbol, cooldown_until_bar_ts) VALUES (?, ?)",
                    (sym.value, until_ts.isoformat()),
                )

            self._conn.execute(
                """
                INSERT INTO equity_snapshots (
                    run_id, ts, total_equity_usdt, cash_usdt, reserved_usdt,
                    hwm_usdt, daily_start_equity_usdt, daily_start_date,
                    realized_pnl_usdt, cumulative_fees_usdt, drawdown_pct
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    utc_ts.isoformat(),
                    str(equity),
                    str(portfolio.cash_usdt),
                    str(portfolio.reserved_usdt),
                    str(portfolio.equity_hwm),
                    str(portfolio.daily_start_equity),
                    portfolio.daily_start_date.isoformat()
                    if portfolio.daily_start_date is not None
                    else None,
                    str(portfolio.realized_pnl_usdt),
                    str(portfolio.cumulative_fees_quote_equiv),
                    str(dd_pct),
                ),
            )

    def load_portfolio_state(self) -> PortfolioState | None:
        """Reconstruct latest PortfolioState from SQLite, or None if never initialized."""
        snap = self._conn.execute(
            "SELECT * FROM equity_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if snap is None:
            return None

        positions: dict[Symbol, Position] = {}
        for row in self._conn.execute("SELECT * FROM positions").fetchall():
            sym = Symbol.parse(str(row["symbol"]))
            positions[sym] = Position(
                symbol=sym,
                qty=Decimal(str(row["qty"])),
                avg_entry_price=Decimal(str(row["avg_entry_price"])),
                stop_price=Decimal(str(row["stop_price"])),
                highest_close=Decimal(str(row["highest_close"])),
                opened_at=datetime.fromisoformat(str(row["opened_at"])).astimezone(UTC),
                total_cost_quote=Decimal(str(row["total_cost_quote"])),
            )

        dust: dict[Symbol, DustBalance] = {}
        for row in self._conn.execute("SELECT * FROM dust_balances").fetchall():
            sym = Symbol.parse(str(row["symbol"]))
            dust[sym] = DustBalance(
                symbol=sym,
                asset=str(row["asset"]),
                qty=Decimal(str(row["qty"])),
                updated_at=datetime.fromisoformat(str(row["updated_at"])).astimezone(UTC),
            )

        cooldowns: dict[Symbol, datetime] = {}
        for row in self._conn.execute("SELECT * FROM cooldowns").fetchall():
            sym = Symbol.parse(str(row["symbol"]))
            cooldowns[sym] = datetime.fromisoformat(str(row["cooldown_until_bar_ts"])).astimezone(
                UTC
            )

        daily_date = (
            date.fromisoformat(str(snap["daily_start_date"]))
            if snap["daily_start_date"] is not None
            else None
        )
        return PortfolioState(
            cash_usdt=Decimal(str(snap["cash_usdt"])),
            reserved_usdt=Decimal(str(snap["reserved_usdt"])),
            positions=positions,
            dust=dust,
            cooldown_until_bar_ts=cooldowns,
            realized_pnl_usdt=Decimal(str(snap["realized_pnl_usdt"])),
            cumulative_fees_quote_equiv=Decimal(str(snap["cumulative_fees_usdt"])),
            equity_hwm=Decimal(str(snap["hwm_usdt"])),
            daily_start_equity=Decimal(str(snap["daily_start_equity_usdt"])),
            daily_start_date=daily_date,
        )

    def list_equity_snapshots(self) -> list[EquitySnapshotRow]:
        """Return all persisted equity snapshots in chronological insertion order."""
        rows = self._conn.execute("SELECT * FROM equity_snapshots ORDER BY id ASC").fetchall()
        return [
            EquitySnapshotRow(
                ts=datetime.fromisoformat(str(r["ts"])).astimezone(UTC),
                total_equity_usdt=Decimal(str(r["total_equity_usdt"])),
                cash_usdt=Decimal(str(r["cash_usdt"])),
                reserved_usdt=Decimal(str(r["reserved_usdt"])),
                hwm_usdt=Decimal(str(r["hwm_usdt"])),
                daily_start_equity_usdt=Decimal(str(r["daily_start_equity_usdt"])),
                daily_start_date=(
                    date.fromisoformat(str(r["daily_start_date"]))
                    if r["daily_start_date"] is not None
                    else None
                ),
                realized_pnl_usdt=Decimal(str(r["realized_pnl_usdt"])),
                cumulative_fees_usdt=Decimal(str(r["cumulative_fees_usdt"])),
                drawdown_pct=Decimal(str(r["drawdown_pct"])),
            )
            for r in rows
        ]

    # --- System Flags ---

    def set_flag(self, key: str, value: str, *, updated_at: datetime | None = None) -> None:
        """Upsert a persistent system flag."""
        ts = ensure_utc(updated_at) if updated_at is not None else datetime.now(UTC)
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO system_flags (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, ts.isoformat()),
            )

    def get_flag(self, key: str) -> str | None:
        """Read a system flag value, or None if unset."""
        row = self._conn.execute(
            "SELECT value FROM system_flags WHERE key = ?",
            (key,),
        ).fetchone()
        return str(row["value"]) if row is not None else None

    def delete_flag(self, key: str) -> None:
        """Delete a system flag if present."""
        with self.transaction():
            self._conn.execute("DELETE FROM system_flags WHERE key = ?", (key,))

    def get_bool_flag(self, key: str, *, default: bool = False) -> bool:
        """Read a boolean system flag ('true'/'false')."""
        val = self.get_flag(key)
        if val is None:
            return default
        return val.lower() in {"true", "1", "yes"}
