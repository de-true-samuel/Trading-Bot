# TradingBot — Complete Project Overview & Technical Specification

> **Document Purpose:** Comprehensive single-file technical reference describing what **TradingBot** is, how every subsystem works, and the exact mathematical, architectural, risk, OMS, storage, backtesting, CLI, and operational specifications implemented in the repository.

---

## Table of Contents

1. [Project Overview & Design Philosophy](#1-project-overview--design-philosophy)
2. [Architecture & Module Boundaries](#2-architecture--module-boundaries)
3. [Market Universe, Data Pipeline & Time Discipline](#3-market-universe-data-pipeline--time-discipline)
4. [Quantitative Strategy Specification](#4-quantitative-strategy-specification)
5. [Position Sizing, Portfolio Accounting & Risk Engine](#5-position-sizing-portfolio-accounting--risk-engine)
6. [Execution Engine, OMS & Reconciliation](#6-execution-engine-oms--reconciliation)
7. [Configuration Schema & SQLite Persistence](#7-configuration-schema--sqlite-persistence)
8. [Backtesting, Empirical Validation & Shadow Parity](#8-backtesting-empirical-validation--shadow-parity)
9. [Observability, Alerting, CLI & Deployment Infrastructure](#9-observability-alerting-cli--deployment-infrastructure)
10. [Verification Suite & Current Rollout Status](#10-verification-suite--current-rollout-status)

---

## 1. Project Overview & Design Philosophy

**TradingBot** is a deterministic, long-only crypto spot trend-following trading system targeting **BTC/USDT** and **ETH/USDT** on **Bybit Spot** (`1x` unleveraged) on **`4h` UTC-aligned closed candles**.

### Core Objectives
- Capture sustained directional crypto uptrends while preserving capital in USDT cash during prolonged bear markets or sideways drawdowns.
- Guarantee **code parity** across research (`backtest`), live-feed simulation (`shadow`), and real-capital execution (`live`): all three modes share the exact same `TrendFollowingStrategy`, `RiskManager`, and `PortfolioState` domain logic.
- Prevent common production failures through strict invariant enforcement: zero-I/O `Decimal` financial arithmetic, lookahead-proof market views, write-ahead SQLite order persistence, idempotent `clientOrderId` tracking, exchange balance/order reconciliation, and multi-layer circuit breakers.

### Explicit Non-Goals (v1)
- No margin, leverage, perpetual futures, or short-selling.
- No sub-minute / tick-level HFT execution or long-lived WebSocket state machines.
- No machine-learning / LLM alpha generation or dynamic altcoin universe screening.
- No web dashboard UI (operated cleanly via the `bot` CLI, structured JSON logs, SQLite, CSV exports, and push alerts).

### Execution Modes

| Mode | Market Data | Execution Target | Hard Stop on Exchange | State Store |
| :--- | :--- | :--- | :--- | :--- |
| **`backtest`** | Local curated Parquet (`bybit` or `binance`) | Event-driven `BacktestSimulator` | Modeled intrabar (`bar.low <= stop_price`) | In-memory -> `summary.md`, `metrics.json`, `trades.csv`, `equity_curve.csv`, `validation.md` |
| **`shadow`** | Live REST feed (`bybit` via CCXT or `binance` via `data-api.binance.vision`) | Local `ShadowExchangePort` simulated spot wallet using live top-of-book quotes | Configurable (`false` default) | Persistent SQLite (`runs/shadow.sqlite`) + JSONL logs |
| **`live`** | Live Bybit REST (`CcxtExchangePort`) | Real Bybit Spot dedicated subaccount (`ccxt.bybit`) | Enabled (`enable_exchange_hard_stop = true` in `config/live.toml`) | Persistent SQLite (`runs/live.sqlite`) + JSONL logs |

---

## 2. Architecture & Module Boundaries

The repository uses a **Ports & Adapters (Hexagonal)** layout under `src/bot/` (Python `>= 3.12, < 3.15`, packaged with `hatchling` and managed via `uv`):

```text
src/bot/
├── domain/       Zero-I/O core primitives, Decimal math, Order FSM, PortfolioState (strict mypy)
├── strategy/     Lookahead-proof MarketView, EMA/ATR/Donchian indicators, TrendFollowingStrategy
├── risk/         ATR risk sizing, exposure/liquidity caps, Chandelier stops, circuit breakers (strict mypy)
├── execution/    ExchangePort protocol, idempotent OMS, reconcile_state, flatten_all (strict mypy)
├── data/         MarketDataPort protocol, OHLCV schema validation, ParquetCandleStore, sync_ohlcv
├── backtest/     BacktestSimulator, metrics/benchmark/gates, IS/OOS + walk-forward + sensitivity
├── adapters/     CcxtMarketDataAdapter, BinanceVisionDataAdapter, CcxtExchangePort, ShadowExchangePort
├── storage/      SQLite WAL-mode ACID repository & versioned DDL migrations
├── alerts/       NotifierPort, HttpNotifier (Telegram, Discord, Heartbeat), RecordingNotifier
├── runtime/      TradingDaemon (4h loop), InstanceLock, export_ledger_csv, audit_shadow_parity
├── config.py     Immutable strict Pydantic v2 config + RuntimeSecrets + SHA-256 config_hash
├── logging.py    structlog configuration, JSON rotation, secret redaction
└── cli.py        Typer CLI entrypoint (`bot`)
```

### Precision & Typing Rules
1. **Strict `mypy` Overrides (`pyproject.toml`):** `bot.domain.*`, `bot.risk.*`, and `bot.execution.*` enforce `disallow_untyped_defs`, `disallow_incomplete_defs`, `disallow_untyped_calls`, `disallow_untyped_decorators`, `disallow_any_generics`, `no_implicit_reexport`, and `warn_return_any`.
2. **Numeric Representation:**
   - All money, prices, quantities, fees, PnL, stop levels, and exchange filter checks use finite **`Decimal`** (`ensure_finite_decimal()`). NaN/Infinity raises `InvalidDomainValueError`.
   - `float64` is confined strictly to vectorized `pandas` indicator computations (`EMA`, `ATR`, `Donchian`) in `bot.strategy.indicators` and post-run performance statistics in `bot.backtest.metrics`, before clean boundary conversion.
3. **Single-Process Concurrency:** `TradingDaemon` runs synchronously in a single thread guarded by an OS-level non-blocking advisory lock (`InstanceLock` using `fcntl.flock` on POSIX / `msvcrt.locking` on Windows + PID file) so two daemons cannot operate on the same SQLite database simultaneously.

---

## 3. Market Universe, Data Pipeline & Time Discipline

### 3.1 Venue & Universe Rules
- **Target Execution Exchange:** `bybit` Spot (`market_type = "spot"`, `quote_currency = "USDT"`).
- **Static Whitelist:** `["BTC/USDT", "ETH/USDT"]` (`Symbol` enforces normalized `BASE/QUOTE` uppercase strings).
- **Market Metadata Refresh:** `load_markets()` caches exchange precision/minima (`step_size`, `tick_size`, `min_amount`, `min_cost`, `active`) and refreshes every `24h` (or upon `force_refresh=True`).
- **Stablecoin Depeg Protection (`_check_stablecoin_peg`):** Halts new entries and emits a `CRITICAL` alert if USD-stablecoin deviation exceeds `stablecoin_depeg_max_pct = 0.02` (`2.0%`).

### 3.2 UTC Timezone & Closed-Bar Contract
- **UTC-Only Invariant:** Every datetime passes through `ensure_utc()`. Naive datetimes raise `InvalidDomainValueError`, enforced statically via Ruff's `DTZ` lint rule set.
- **Bar Open Convention:** A `4h` candle timestamp `t` represents the **open** of `[t, t + 4h)` (`00:00`, `04:00`, `08:00`, `12:00`, `16:00`, `20:00 UTC`).
- **Close Readiness & Grace Delay:** Bar `t` is considered finalized and closed only when `now_utc >= t + 4h + bar_close_grace_seconds` (`5s` default). Incomplete active candles are dropped by `filter_closed_candles()`.

### 3.3 OHLCV Validation & Missing Data Policy
`validate_ohlcv_frame()` (`bot.data.validation`) enforces:
- Columns: `["timestamp", "open", "high", "low", "close", "volume"]` (Parquet schema `OHLCV_ARROW_SCHEMA` with Snappy compression).
- Strictly monotonic increasing UTC timestamps with zero duplicates and grid alignment (`is_timeframe_aligned()`).
- Price sanity: `open, high, low, close > 0`, `low <= min(open, close)`, `high >= max(open, close)`, `volume >= 0`, no `NaN`/`inf`.
- **No Silent Forward-Fill in Live/Shadow:** If the latest closed candle is missing or corrupt, `TradingDaemon`:
  1. Blocks new entries for that symbol (`entry_blocked_symbols`) while still running protective stop / emergency checks on open positions.
  2. Emits at most **one** `WARNING` (`DATA_GAP`) alert per `(symbol, bar_ts)` via `_warn_gap_once()` (avoiding alert storms during transient delays).
  3. Allows catch-up polling up to `entry_freshness_minutes` (`15m`), after which `_exhausted_gap_bars` suppresses further entry retries for that bar.

### 3.4 Historical Market Data Sources & Storage
- **Storage Layout (`ParquetCandleStore`):**
  - Immutable raw chunks: `data/raw/<exchange>/<BASE>_<QUOTE>_<tf>.parquet`
  - Validated deduplicated store: `data/curated/<exchange>/<BASE>_<QUOTE>_<tf>.parquet`
- **Adapters:**
  - `CcxtMarketDataAdapter`: Public Bybit Spot REST OHLCV/ticker/orderbook/markets with `enableRateLimit=True` and exponential backoff (`1s, 2s, 4s` + jitter, `max_retries=3`).
  - `BinanceVisionDataAdapter`: Direct `httpx` client for `https://data-api.binance.vision` (`/api/v3/klines`, `/api/v3/ticker/bookTicker`, `/api/v3/depth`), supporting both 13-digit ms and 16-digit us timestamps (`_parse_binance_ts`), retries on HTTP `418/429/5xx`, and zero API keys required—enabling full offline/local sync and Shadow testing when Bybit DNS/geo restrictions apply on a dev machine.

---

## 4. Quantitative Strategy Specification

Implemented in `bot.strategy.TrendFollowingStrategy` consuming lookahead-capped `MarketView` objects (`view.df` sliced strictly to `timestamp <= decision_ts`).

### 4.1 Indicators (`bot.strategy.indicators`)
- `ema(series, period)`: Causal EWMA (`ewm(span=period, adjust=False)` after minimum periods). Defaults: `ema_fast_period = 50`, `ema_slow_period = 200`.
- `atr(high, low, close, period)`: Wilder-smoothed Average True Range (`atr_period = 14`).
- `donchian_upper(high, period)`: Rolling `period`-bar max of **prior** highs (`high.rolling(20).max().shift(1)` — excluded current bar prevents tautological `high[t] > high[t]`). Default: `donchian_entry_period = 20` (~3.3 days).
- `donchian_lower(low, period)`: Rolling `period`-bar min of **prior** lows (`low.rolling(10).min().shift(1)`). Default: `donchian_exit_period = 10` (~1.7 days).
- **Warmup Requirement:** `warmup_bars = 250` closed `4h` bars (~41.7 days). No indicators or signals are emitted below `250` bars.

### 4.2 Entry & Exit Rules
At each closed bar `t`:

1. **If Position Already Open on Symbol (`position is not None`):**
   - **Trailing Stop Exit (`ExitReason.TRAILING_STOP`):** Triggered if `close[t] <= position.stop_price`.
   - **Trend Channel Exit (`ExitReason.DONCHIAN_EXIT`):** Else triggered if `close[t] < donchian_exit_low[t]`.
   - *(Exits are always emitted first before evaluating new entries so freed capital is visible.)*
2. **If Flat on Symbol (`position is None`):**
   - **Cooldown Gate:** Skip if `t < portfolio.cooldown_until_bar_ts[symbol]`. After any stop-loss exit (`TRAILING_STOP` or `INTRABAR_STOP`), cooldown is set for `stop_cooldown_bars = 3` bars (`12` hours).
   - **Volatility Sanity:** Require `ATR(14)[t] > 0`.
   - **Long Entry (`SignalAction.ENTER`):**
     $$\text{close}[t] > \text{DonchianUpper}_{20}[t] \quad \land \quad \text{EMA}_{50}[t] > \text{EMA}_{200}[t]$$
   - **Priority & Deterministic Tie-Break:** Candidates ranked descending by normalized momentum score, then lexicographically ascending by symbol:
     $$\text{priority\_score} = \frac{\text{close}[t] - \text{EMA}_{50}[t]}{\text{ATR}_{14}[t]}$$
   - **Pyramiding:** Disabled (`max 1` open position per symbol). No fixed take-profit target.

---

## 5. Position Sizing, Portfolio Accounting & Risk Engine

Implemented in `bot.risk.RiskManager` and `bot.domain.PortfolioState` using exact `Decimal` math.

### 5.1 Volatility-Normalized Sizing & Capital Caps
Given total mark-to-market equity $E = \text{cash\_usdt} + \text{reserved\_usdt} + \sum (\text{qty}_s \cdot \text{mark}_s)$:

1. **ATR Risk Sizing:**
   $$\text{stop\_distance} = 2.5 \times \text{ATR}_{14}$$
   $$\text{risk\_budget} = E \times 0.01 \quad (\text{1.0\% of equity})$$
   $$\text{raw\_qty} = \frac{\text{risk\_budget}}{\text{stop\_distance}}$$
   $$\text{initial\_stop} = \max\left(0,\ \text{bar\_close} - \text{stop\_distance}\right)$$
2. **Exposure & Buffer Caps (applied strictly before quantization):**
   - Single-position notional cap: `E * 0.50` (`max_position_notional_pct = 0.50`).
   - Total deployed cap: `(E * 0.95) - currently_deployed - reserved_additional_usdt` (`max_total_deployed_pct = 0.95`).
   - Mandatory cash reserve: `free_cash - (E * 0.05)` (`min_cash_buffer_pct = 0.05`).
   - Max concurrent positions: `2` (`max_concurrent_positions = 2`).
   - `capped_qty = min(raw_qty, allowed_notional / quant_price)`.

### 5.2 Exchange Precision Quantization & Filter Validation (`bot.domain.precision`)
- **Rounding Rule (`floor_to_step`):** Quantities always round **`ROUND_DOWN`** to an exact integer multiple of `rules.step_size`; limit prices round **`ROUND_DOWN`** to `rules.tick_size`.
- **Entry Filter Check (`validate_order_filters`):** Requires `rules.active == True`, `quant_qty >= rules.min_amount`, and `quant_qty * quant_price >= rules.min_cost * 1.05` (`min_cost_safety_mult = 1.05`). Exits use `cost_safety_mult = 1.0`.

### 5.3 Monotonic Chandelier Trailing Stop
At each subsequent bar close while a position remains open:
$$\text{highest\_close}_{\text{new}} = \max(\text{highest\_close}_{\text{prev}}, \text{close}[t])$$
$$\text{stop}_{\text{candidate}} = \max(0,\ \text{highest\_close}_{\text{new}} - 3.0 \times \text{ATR}_{14}[t])$$
$$\text{stop}_{\text{new}} = \max(\text{stop}_{\text{prev}}, \text{stop}_{\text{candidate}})$$
`stop_price` is strictly non-decreasing over the life of a position.

### 5.4 Pre-Trade Liquidity Guard & Circuit Breakers
- **Spread Guard:** Rejects entry if `(best_ask - best_bid) / mid_price > 0.003` (`30 bps`).
- **Price Deviation Guard:** Rejects entry if `|mid_price - bar_close| / bar_close > 0.015` (`1.5%`).
- **Daily Loss Limit:** Pauses new entries until `00:00 UTC` next day if `(daily_start_equity - equity) / daily_start_equity >= 0.03` (`-3.0%`).
- **Max Drawdown Kill-Switch:** When `(equity_hwm - equity) / equity_hwm >= 0.15` (`-15.0%`), triggers `flatten_all()`, sets persistent SQLite flag `kill_switch_active = "true"`, emits `CRITICAL` alert, and halts trading across restarts until manual operator reset.
- **Consecutive Rejection Halt:** Halts entries and alerts when exchange order rejections reach `max_consecutive_rejections = 5`.

### 5.5 Spot Fee & Dust Accounting (`PortfolioState.apply_fill`)
- Duplicate fills (`fill_id` already seen) raise `DuplicateFillError`.
- **Spot Buy:** `cash_usdt` decreases by `qty * price` (plus quote fee if `fee_asset == QUOTE`), while net received base asset equals `qty - fee_amount` if `fee_asset == BASE`—ensuring subsequent sells never fail with `InsufficientFunds`.
- **Spot Sell & Dust:** If remaining base after sell is `> 0` yet `< rules.min_amount` or `< rules.min_cost`, it moves into `portfolio.dust[symbol]` (`DustBalance`) and the active position is cleanly closed without infinite retry loops.

---

## 6. Execution Engine, OMS & Reconciliation

Implemented in `bot.execution` (`ExecutionEngine`, `reconcile_state`, `flatten_all`) and `bot.adapters.CcxtExchangePort`.

### 6.1 Deterministic `clientOrderId` & Order State Machine
- **Format (`make_client_order_id`):** `tb-{bt|sh|lv}-{BASEQUOTE}-{epoch_sec}-{b|s}-{seq:02d}` (e.g., `tb-lv-BTCUSDT-1770940800-b-01`, max length `<= 36` chars for Bybit UTA `orderLinkId`).
- **States (`OrderStatus`):**
  - Active: `CREATED`, `SUBMITTING`, `OPEN`, `PARTIALLY_FILLED`, `UNKNOWN_NEEDS_RECONCILE`.
  - Terminal: `FILLED`, `CANCELED`, `REJECTED`, `EXPIRED`.
  - Illegal state transitions raise `InvalidOrderTransitionError`.

### 6.2 Marketable Limit Collar & TTL Execution Flow
1. **Price Collar:**
   - Standard entry (`BUY`): `limit = quantize_price(best_ask * (1 + 0.002), rules, Side.BUY)` (`+20 bps` collar).
   - Standard exit (`SELL`): `limit = quantize_price(best_bid * (1 - 0.002), rules, Side.SELL)` (`-20 bps` collar).
   - Emergency flatten/stop (`EMERGENCY`): uses `emergency_collar_pct = 0.005` (`50 bps`) or `MARKET` order.
2. **Write-Ahead Intent & Polling:**
   - Persist `OrderStatus.CREATED` row to SQLite **before** calling `exchange.create_order()`.
   - Transition to `SUBMITTING`, submit order; if `ExchangeTimeoutError` occurs, mark `UNKNOWN_NEEDS_RECONCILE` rather than blindly retrying `create_order()`.
   - Poll `fetch_order_by_client_id()` every `order_poll_interval_seconds = 2s` up to `order_ttl_seconds = 15s`.
   - If still open/partial past TTL, invoke `cancel_order()` (Bybit UTA queries open/closed orders by `orderLinkId`, cancels with `id=None` + `{"orderLinkId": cid}`, and follows up with `fetch_order_by_client_id()` to record any late/partial fill).
   - Track actual vs. signal price as `implementation_shortfall_bps`.

### 6.3 Optional Exchange-Resident Hard Stop (`enable_exchange_hard_stop`)
- Enabled in `config/live.toml` (`true`); configurable via `execution.enable_exchange_hard_stop`.
- Immediately upon BUY fill, `compute_hard_stop_prices()` places a protective `OrderType.STOP_LIMIT` `SELL` order on Bybit (`orderFilter = "StopOrder"`) at `2.0 * (entry - initial_stop)` risk distance below entry with a `1.0%` limit collar (`hard_stop_limit_collar_pct = 0.01`).
- Prior to executing any strategy exit, trailing stop exit, or emergency flatten, active protective stops are canceled cleanly via `cancel_protective_stops()`.

### 6.4 Startup & Pre-Bar Reconciliation (`reconcile_state`)
Run on `TradingDaemon.startup()` and before every `4h` bar cycle:
1. Resolve any local active/ambiguous orders against live exchange open/closed orders and fetch their fills.
2. Compare reconciled local Spot position & USDT balances against `exchange.fetch_balance()`.
3. On unresolved mismatch (beyond dust tolerance), set `reconciliation_halted = "true"` in SQLite `system_flags`, skip new entries, emit a `CRITICAL` alert, and await operator intervention.

---

## 7. Configuration Schema & SQLite Persistence

### 7.1 Configuration Hierarchy (`src/bot/config.py`)
`load_config(path)` loads `config/base.toml`, deep-merges the optional override TOML (`config/backtest.toml`, `config/shadow.toml`, `config/live.toml`), and validates into an immutable `BotConfig` (`frozen=True, extra="forbid"`). Startup computes a canonical SHA-256 `config_hash()`.

| Section | Parameter | Default (`base.toml`) | Bounds |
| :--- | :--- | :--- | :--- |
| **top** | `mode` | `"shadow"` | `"backtest" \| "shadow" \| "live"` |
| **exchange** | `name`, `market_type`, `quote_currency` | `"bybit"`, `"spot"`, `"USDT"` | `bybit`, `spot`, len 2..12 |
| **exchange** | `universe` | `("BTC/USDT", "ETH/USDT")` | non-empty unique `BASE/QUOTE` |
| **exchange** | `metadata_refresh_hours`, `stablecoin_depeg_max_pct` | `24`, `"0.02"` | `1..168`, `(0, 0.10]` |
| **strategy** | `timeframe`, `bar_close_grace_seconds`, `warmup_bars` | `"4h"`, `5`, `250` | `"4h"`, `0..60`, `200..2000` (> `ema_slow`) |
| **strategy** | `donchian_entry_period`, `donchian_exit_period` | `20`, `10` | `2..200`, `2..200` |
| **strategy** | `ema_fast_period`, `ema_slow_period`, `atr_period`, `stop_cooldown_bars` | `50`, `200`, `14`, `3` | `ema_slow > ema_fast`, `atr 2..100`, `0..100` |
| **risk** | `risk_per_trade_pct`, `atr_initial_stop_mult`, `atr_trailing_stop_mult` | `"0.01"`, `"2.5"`, `"3.0"` | `(0, 0.05]`, `(0, 10]`, `(0, 15]` |
| **risk** | `max_position_notional_pct`, `max_total_deployed_pct`, `min_cash_buffer_pct` | `"0.50"`, `"0.95"`, `"0.05"` | `deployed + buffer <= 1.0` |
| **risk** | `max_concurrent_positions`, `daily_loss_limit_pct`, `max_drawdown_pct`, `max_consecutive_rejections` | `2`, `"0.03"`, `"0.15"`, `5` | `1..50`, `(0, 0.20]`, `(0, 0.50]`, `1..50` |
| **risk** | `max_spread_pct`, `max_price_deviation_pct`, `min_cost_safety_mult` | `"0.003"`, `"0.015"`, `"1.05"` | `(0, 0.05]`, `(0, 0.10]`, `1.0..2.0` |
| **execution** | `limit_collar_pct`, `emergency_collar_pct`, `order_ttl_seconds`, `order_poll_interval_seconds` | `"0.002"`, `"0.005"`, `15`, `2` | `poll <= ttl` |
| **execution** | `entry_freshness_minutes`, `backtest_fee_bps`, `backtest_slippage_bps` | `15`, `"10"`, `"5"` | `1..120`, `0..100`, `0..100` |
| **execution** | `enable_exchange_hard_stop`, `hard_stop_risk_mult`, `hard_stop_limit_collar_pct` | `false` (`true` in `live.toml`), `"2.0"`, `"0.01"` | `1.0..5.0`, `0..0.10` |
| **observability** | `log_level`, `log_json`, `log_retention_days`, `heartbeat_interval_seconds`, `alert_timeout_seconds` | `"INFO"`, `true`, `14`, `60`, `5` | `1..365`, `5..3600`, `1..30` |
| **backtest** | `initial_equity_usdt`, `fill_on`, `data_source` | `"10000"`, `"next_open"`, `"bybit"` | `> 0`, `"next_open"\|"close"`, `"bybit"\|"binance"` |

**Secrets (`RuntimeSecrets`):** Loaded strictly from environment variables / `.env` (never TOML): `BYBIT_API_KEY`, `BYBIT_API_SECRET`, `BYBIT_TESTNET`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `DISCORD_WEBHOOK_URL`, `HEARTBEAT_PING_URL`.

### 7.2 SQLite Schema & Persistence Guarantees (`bot.storage`)
`SqliteStateRepository` configures `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=5000`, and wraps multi-step mutations in `BEGIN IMMEDIATE` transactions.

Migrated tables (`src/bot/storage/migrations.py`, migrations `001` & `002`):
1. `schema_migrations` (`version` PK, `applied_at`)
2. `runs` (`run_id` PK, `mode`, `started_at`, `ended_at`, `config_hash`, `status`)
3. `orders` (`client_order_id` PK, `run_id` FK, `exchange_order_id`, `symbol`, `side`, `order_type`, `time_in_force`, `qty`, `limit_price`, `stop_price`, `filled_qty`, `avg_fill_price`, `status`, `bar_ts`, `created_at`, `updated_at`)
4. `fills` (`fill_id` PK, `client_order_id` FK, `symbol`, `side`, `qty`, `price`, `fee_amount`, `fee_asset`, `ts`)
5. `positions` (`symbol` PK, `qty`, `avg_entry_price`, `stop_price`, `highest_close`, `opened_at`, `total_cost_quote`)
6. `dust_balances` (`symbol` PK, `asset`, `qty`, `updated_at`)
7. `cooldowns` (`symbol` PK, `cooldown_until_bar_ts`)
8. `equity_snapshots` (`id` PK AUTOINCREMENT, `run_id` FK, `ts`, `total_equity_usdt`, `cash_usdt`, `reserved_usdt`, `hwm_usdt`, `daily_start_equity_usdt`, `daily_start_date`, `realized_pnl_usdt`, `cumulative_fees_usdt`, `drawdown_pct`)
9. `system_flags` (`key` PK, `value`, `updated_at`) — stores `kill_switch_active`, `reconciliation_halted`, `consecutive_rejections`, and `last_bar_<SYMBOL>`.

---

## 8. Backtesting, Empirical Validation & Shadow Parity

### 8.1 Event-Driven Simulation (`BacktestSimulator`)
- **Fill Model:**
  - `fill_on="next_open"` (default research mode): orders fill on next bar open with adverse slippage (`open * (1 + 5 bps)` for BUY, `open * (1 - 5 bps)` for SELL).
  - `fill_on="close"`: matches `TradingDaemon` close-time execution (used by `audit_shadow_parity()`).
  - **Conservative Intrabar Stop:** If open position has `bar.low <= stop_price`, fills exit at `min(bar.open, stop_price) * (1 - slippage)`.
- **Fees & Annualization:** `10 bps` fee per side (`30 bps` round-trip total cost with `5 bps` slippage); Sharpe and Sortino annualize via `sqrt(2190)` (`365 * 6` `4h` bars/year).

### 8.2 Quantitative Promotion Gate (`evaluate_promotion_gate`)
A backtest passes `gate_passed` iff all hold:
- `sharpe_ratio >= 1.0`
- `profit_factor >= 1.3`
- `max_drawdown_pct <= 0.25` (`25.0%`)
- `trade_count >= 100`
- `calmar_ratio > benchmark_50_50.calmar_ratio`

### 8.3 Recorded Empirical Validation (`2020-01-01` -> `2026-12-05`, Binance `4h`, 15,184 bars)
Observed results in `runs/validation_2020_2026/` (`summary.md` & `validation.md`):
- **Full Sample (`BTC/USDT` + `ETH/USDT`, 10,000 USDT start):** Return `189.76%` (Final Equity `28,976.03 USDT`), CAGR `16.58%`, Sharpe `1.24`, Sortino `1.94`, Calmar `1.12`, Max DD `14.86%`, Trades `272` (`34.19%` win rate, PF `1.71`, Total Fees `2,982.90 USDT`) — **Promotion Gate: PASS** vs. 50/50 Buy-and-Hold Calmar `0.44` (Max DD `79.59%`).
- **In-Sample (`< 2024-01-01`):** Return `112.65%`, CAGR `20.74%`, Sharpe `1.42`, Calmar `1.73`, Max DD `12.01%`, PF `1.99`, Trades `162`.
- **Out-of-Sample (`>= 2024-01-01`):** Return `36.25%`, CAGR `11.14%`, Sharpe `0.96`, Calmar `0.75`, Max DD `14.86%`, PF `1.50`, Trades `110`.
- **Parameter Sensitivity (±20% 27-point grid across Entry `16/20/24`, Exit `8/10/12`, StopMult `2.0/2.5/3.0`):** `100.0%` profitable, `92.6%` (`25/27`) with `Sharpe >= 0.8`.

### 8.4 Shadow-vs-Backtest Parity Engine (`bot.runtime.parity`)
`audit_shadow_parity()` compares persisted Shadow orders/snapshots over the exact burn-in window against a fresh `BacktestSimulator(..., fill_on="close")` run seeded with pre-window warmup bars:
- Maps snapshots via `latest_expected_closed_bar_open()` to aligned bar boundaries.
- Tracks completed trades (`BacktestResult.trades`) AND still-open entries (`BacktestResult.open_entry_timestamps`), filtering out `STOP_LIMIT` protective orders.
- Fails if `missing_in_shadow` or `extra_in_shadow` is non-empty, `avg_slippage_bps > 2 * backtest_slippage_bps` (`10 bps` default cap), `unclean_order_ids` (`REJECTED`/`UNKNOWN_NEEDS_RECONCILE`) > 0, or `reconciliation_halted == True`.
- Exports `parity.json` and `parity.md`.

---

## 9. Observability, Alerting, CLI & Deployment Infrastructure

### 9.1 Logging & Notifications
- **`bot.logging`:** `structlog` with rotating JSONL output (`logs/bot.jsonl`, 14-day retention) and processor-level secret scrubbing (`redact_secrets`).
- **`bot.alerts.HttpNotifier`:** Non-blocking best-effort delivery (exceptions caught/logged, never crash trading loop) to **Telegram** (`sendMessage`), **Discord** (webhook embeds), and external dead-man's-switch heartbeat URLs (`ping_heartbeat()`). Alerts are tiered `INFO`, `WARNING`, and `CRITICAL`.

### 9.2 Full CLI Command Reference (`bot` -> `bot.cli:app`)

| Command | Key Options | Function |
| :--- | :--- | :--- |
| `bot config-check` | `--config` | Load, validate, and print `mode` + SHA-256 `config_hash`. |
| `bot data sync` | `--config`, `--source [bybit\|binance]`, `--symbols`, `--timeframe`, `--since` | Incrementally fetch, validate, and store raw/curated OHLCV Parquet files. |
| `bot backtest` | `--config`, `--source`, `--out`, `--validate`, `--split-date` | Run backtest and optional IS/OOS + walk-forward + sensitivity suite. |
| `bot preflight` | `--config`, `--source`, `--check-network/--no-check-network`, `--send-test-alert` | Check config, secrets, SQLite halt flags, OS lock, live feed, and alerts. |
| `bot run` | `--mode [shadow\|live]`, `--config`, `--source`, `--max-cycles` | Start the `4h` bar-aligned `TradingDaemon`. |
| `bot parity-check` | `--config`, `--source`, `--sync-first`, `--out` | Audit Shadow orders & slippage vs `BacktestSimulator` (`parity.json`/`.md`). |
| `bot status` | `--config` | Display balances, active positions/stops, open orders, and halt flags. |
| `bot reconcile` | `--config` | Reconcile SQLite state against live Bybit Spot balances/orders. |
| `bot export-ledger` | `--config`, `--format csv`, `--out` | Export immutable audit ledger CSV of orders, fills, fees, and equity. |
| `bot flatten` | `--config`, `--confirm` | Cancel all open exchange orders, liquidate non-dust holdings, set kill-switch. |

### 9.3 Deployment & Operations (`deploy/` & `docs/RUNBOOKS.md`)
- **`deploy/tradingbot.service` & `deploy/tradingbot-shadow.service`:** Hardened `systemd` units (`User=tradingbot`, `Restart=on-failure`, `RestartSec=10`, `NoNewPrivileges=true`, `ProtectSystem=strict`, `ExecStartPre=...bot config-check`).
- **`deploy/backup_sqlite.sh` + `tradingbot-backup.{service,timer}`:** Daily `02:15 UTC` online hot snapshot (`sqlite3 ... ".backup"`), `PRAGMA integrity_check;`, `gzip` + `gpg --cipher-algo AES256`, `sha256sum`, optional `rclone` off-host sync, and 30-day pruning.
- **`docs/RUNBOOKS.md`:** Operator checklists for daily checks, emergency flatten & key revoke, reconciliation recovery, kill-switch reset, key rotation, between-bar upgrades, and quarterly backup-restore verification drills.

---

## 10. Verification Suite & Current Rollout Status

### Automated Verification Baseline
- **Toolchain & Static Gates:** `uv lock --check`, `ruff check .` (incl. `DTZ`), `ruff format --check .`, strict `mypy` (`74` source files, zero errors), `.pre-commit-config.yaml`, `Makefile`.
- **Test Suites (`176 passed, 2 deselected` non-network tests):**
  - `tests/unit/` + **Hypothesis property tests:** Domain `Decimal` math, `MarketView` anti-lookahead slicing, indicator accuracy, `Order` FSM transitions, ATR sizing & exposure caps, `PortfolioState` fee/dust conservation, config hashing, CLI validation, systemd/backup artifact & online SQLite backup checks.
  - `tests/integration/`: End-to-end backtest simulator & validation artifacts, CCXT Bybit UTA `orderLinkId` lifecycle/cancel follow-up, Binance Vision sync, execution OMS, exchange hard stops, and Shadow-vs-Backtest parity.
  - `tests/drills/test_chaos_drills.py`: Mandatory chaos drills covering create-order timeouts, partial fills leaving dust, 429/503 retries, mid-write process crashes, missing-bar `DATA_GAP` handling, and `-15%` kill-switch flatten + restart persistence.

### Remaining Operator / Live Rollout Steps
1. **Bybit Testnet Network Drill (`V-2`):** Run `pytest -m network` against `BYBIT_TESTNET=true` from a host resolving `api.bybit.com` / Testnet endpoints.
2. **Shadow Burn-In (`O-1`):** Run `bot run --mode shadow` continuously for 14–30 days with `.env` alerts configured, then verify with `bot parity-check`.
3. **Production VPS & Micro-Live → Full Capital (`O-4`, `O-5`):** Provision Linux VPS with `chrony` NTP (`< 500ms` drift), install `deploy/` systemd units + encrypted backups, configure IP-whitelisted Spot-only Bybit subaccount keys, run 30-day Stage 8A Micro-Live (`10%` capital), then fund `100%`.
