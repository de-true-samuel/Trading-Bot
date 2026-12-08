# TradingBot

Long-only crypto spot trend-following bot for `BTC/USDT` and `ETH/USDT` on Bybit Spot (`4h` closed-candle timeframe). Designed around strict separation between core strategy/risk/OMS logic and exchange/storage adapters, deterministic backtesting, WAL-mode SQLite idempotency, and zero-trust execution safety.

---

## Architecture Overview

- **Strategy (`4h` Trend Following):** Long-only `20`-bar Donchian breakout (`10`-bar Donchian exit) gated by `50/200` EMA trend alignment and `3.0 * ATR(14)` Chandelier trailing stop (`2.5 * ATR(14)` initial stop). Strictly closed-bar (`open/high/low/close/volume`), lookahead-proof `MarketView`.
- **Risk Engine:** Fixed fractional `1%` equity risk per trade (`50%` max single-position cap, `95%` max deployed, `5%` cash buffer, max `2` concurrent positions), `3%` daily realized-loss pause, `15%` max-drawdown kill switch, spread & price-deviation collars, and exchange-minimum filter validation using quantized `Decimal` math.
- **OMS & Reconciliation:** Deterministic `clientOrderId` (`tb-<mode>-<sym>-<bar_ts>-<side>-<seq>`), write-ahead SQLite persistence (`BEGIN IMMEDIATE`, WAL mode), bounded limit collars with TTL polling, and strict startup/periodic reconciliation against live balances and open orders.
- **Parity & Validation:** Shared `Strategy` and `RiskManager` code across Backtest (`IS/OOS`, walk-forward, 117-point parameter sensitivity), Shadow Burn-In (`ShadowExchangePort` on live feeds), and Live Spot execution.

---

## Repository Layout

```text
config/                 TOML defaults + mode overrides (default.toml, backtest.toml, shadow.toml, live.toml)
deploy/                 systemd units (tradingbot.service, backup timer) & encrypted SQLite hot-backup script
docs/                   Design spec, architecture, phase roadmap, runbooks, and remaining-work tracker
src/bot/
  domain/               Immutable Decimal primitives, Candle/MarketView types, clientOrderId & rounding helpers
  data/                 MarketDataPort, validation, Parquet OHLCV store, incremental historical sync
  strategy/             Lookahead-proof MarketView, EMA/ATR/Donchian indicators, TrendFollowingStrategy
  risk/                 ATR sizing, exposure/spread/collar guards, Chandelier stops, circuit breakers
  backtest/             Event-driven simulator, performance/drawdown metrics, IS/OOS + walk-forward + sweep
  execution/            ExchangePort, idempotent OMS, reconciliation, emergency flatten
  adapters/             CCXT Bybit adapter, Binance public Vision OHLCV adapter, ShadowExchange, HTTP notifiers
  storage/              SQLite WAL migrations & repository
  runtime/              4h daemon loop, single-instance lock, ledger CSV export, Shadow-vs-Backtest parity audit
  cli.py                Typer `bot` CLI entrypoint
tests/                  Unit, property (Hypothesis), chaos, and integration test suites
```

---

## Quickstart

### 1. Install Dependencies (`uv`)
Requires Python `>= 3.12, < 3.15` and [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync
```

### 2. Configure Secrets
```bash
cp .env.example .env
# Edit .env with Telegram/Discord/Heartbeat URLs and (for Live only) Bybit Spot subaccount API keys.
```
Never place API keys or webhook tokens inside `config/*.toml`.

### 3. Validate Config & Sync Historical `4h` Candles
```bash
uv run bot config-check --config config/default.toml

# Sync 4h OHLCV from Binance public market data (or --source bybit where accessible)
uv run bot data sync --config config/backtest.toml --source binance --since 2020-01-01
```

### 4. Run Backtest & Validation Suite
```bash
uv run bot backtest --config config/backtest.toml --source binance --validate --split-date 2024-01-01
```

### 5. Pre-Flight, Shadow Burn-In & Parity Audit
```bash
# Verify config, secrets layout, SQLite, OS lock, live feed, and optional test alert
uv run bot preflight --config config/shadow.toml --source binance
# uv run bot preflight --config config/shadow.toml --source binance --send-test-alert

# Run live Shadow Mode
uv run bot run --mode shadow --source binance --config config/shadow.toml

# Audit Shadow Mode signal parity and slippage against BacktestSimulator
uv run bot parity-check --config config/shadow.toml --source binance --out runs/parity_latest
```

---

## CLI Reference (`uv run bot --help`)

| Command | Purpose |
| :--- | :--- |
| `bot config-check` | Validate TOML config + print deterministic `config_hash`. |
| `bot data sync` | Incrementally fetch, validate, and store closed OHLCV Parquet bars. |
| `bot backtest` | Run deterministic backtest (`--validate` runs IS/OOS, walk-forward, and parameter sweep). |
| `bot preflight` | Pre-flight check of config, secrets, SQLite flags, OS lock, live data feed, and alerts. |
| `bot run` | Start the `4h` bar-aligned daemon (`--mode shadow` or `--mode live`). |
| `bot parity-check` | Audit persisted Shadow orders/slippage vs. a fresh `BacktestSimulator` run. |
| `bot status` | Show portfolio cash/positions, active orders, and halt/kill-switch flags. |
| `bot reconcile` | Reconcile local SQLite state against live Bybit balances and orders. |
| `bot export-ledger` | Export fills CSV (`--out runs/ledger.csv`) for accounting/audit. |
| `bot flatten --confirm` | Cancel all open exchange orders, flatten non-dust Spot positions, and trip kill switch. |

---

## Development & Verification

```bash
uv run ruff check .
uv run ruff format --check .
uv run python -m mypy
uv run python -m pytest -q --no-cov
```

---

## Production Deployment & Documentation

- [Engineering Lecture Notes](docs/LECTURE_NOTES.md) — Deep, step-by-step pedagogical walkthrough of how and why TradingBot works across data, strategy, exact `Decimal` risk math, OMS timeouts, reconciliation, backtest parity, and safe extensions.
- [System Architecture & Internals](docs/SYSTEM_INTERNALS.md) — High-density engineering guide mapping specifications to actual code, execution flows, decisions/trade-offs, invariants, deviations, and modification rules.
- [Project & Technical Specification](docs/PROJECT_AND_SPECIFICATION.md) — Complete description of the trading system, formulas, OMS, persistence schema, CLI, and validation results.
- [Tech Stack & Tools Reference](docs/TECH_STACK_AND_TOOLS.md) — Inventory of every language, runtime library, dev/test tool, external API, format, and deployment utility used.
- [Operational Runbooks](docs/RUNBOOKS.md) — Emergency flatten, API key revocation, reconciliation recovery, key rotation, between-bar upgrades, and encrypted backup/restore drills.
- [Original Design Spec](docs/SPECIFICATION.md) & [Development Phases](docs/DEVELOPMENT_PHASES.md)
- [Hardening & Rollout Checklist](docs/HARDENING_AND_REMAINING_WORK.md)
- [systemd Service](deploy/tradingbot.service) & [SQLite Encrypted Hot Backup](deploy/backup_sqlite.sh)
