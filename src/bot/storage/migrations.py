"""Versioned SQLite DDL migrations for OMS, portfolio, equity, and flags."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

_MIGRATION_001_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    config_hash TEXT NOT NULL,
    status TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    client_order_id TEXT PRIMARY KEY,
    run_id TEXT REFERENCES runs(run_id),
    exchange_order_id TEXT,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    order_type TEXT NOT NULL,
    time_in_force TEXT NOT NULL,
    qty TEXT NOT NULL,
    limit_price TEXT,
    filled_qty TEXT NOT NULL,
    avg_fill_price TEXT,
    status TEXT NOT NULL,
    bar_ts TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_orders_bar_ts ON orders(bar_ts, symbol);

CREATE TABLE IF NOT EXISTS fills (
    fill_id TEXT PRIMARY KEY,
    client_order_id TEXT NOT NULL REFERENCES orders(client_order_id),
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty TEXT NOT NULL,
    price TEXT NOT NULL,
    fee_amount TEXT NOT NULL,
    fee_asset TEXT NOT NULL,
    ts TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_fills_order ON fills(client_order_id);

CREATE TABLE IF NOT EXISTS positions (
    symbol TEXT PRIMARY KEY,
    qty TEXT NOT NULL,
    avg_entry_price TEXT NOT NULL,
    stop_price TEXT NOT NULL,
    highest_close TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    total_cost_quote TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dust_balances (
    symbol TEXT PRIMARY KEY,
    asset TEXT NOT NULL,
    qty TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cooldowns (
    symbol TEXT PRIMARY KEY,
    cooldown_until_bar_ts TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS equity_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT REFERENCES runs(run_id),
    ts TEXT NOT NULL,
    total_equity_usdt TEXT NOT NULL,
    cash_usdt TEXT NOT NULL,
    reserved_usdt TEXT NOT NULL,
    hwm_usdt TEXT NOT NULL,
    daily_start_equity_usdt TEXT NOT NULL,
    daily_start_date TEXT,
    realized_pnl_usdt TEXT NOT NULL,
    cumulative_fees_usdt TEXT NOT NULL,
    drawdown_pct TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS system_flags (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_MIGRATION_002_SQL = """
ALTER TABLE orders ADD COLUMN stop_price TEXT;
"""

MIGRATIONS: tuple[tuple[int, str], ...] = (
    (1, _MIGRATION_001_SQL),
    (2, _MIGRATION_002_SQL),
)


def apply_migrations(conn: sqlite3.Connection) -> None:
    """Apply all pending SQLite schema migrations atomically."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        );
        """
    )
    applied_rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
    applied_versions = {int(row[0]) for row in applied_rows}

    now_iso = datetime.now(UTC).isoformat()
    for version, sql in MIGRATIONS:
        if version in applied_versions:
            continue
        conn.executescript(sql)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (version, now_iso),
        )
        conn.commit()
