# Trading Bot — Phased Development Plan

> **Baseline:** This plan implements the locked specification in [SPECIFICATION.md](SPECIFICATION.md) for a long-only crypto spot trend-following bot on Bybit (`BTC/USDT`, `ETH/USDT`, `4h` UTC candles) using Python `>=3.12`, `ccxt`, `pydantic`, `pandas`, `pyarrow`, `structlog`, `typer`, `httpx`, and SQLite.
>
> **Core Engineering Rule:** Never skip an exit gate. Each phase builds strictly on verified invariants from the previous phase, and **external accounts/credentials/infrastructure are deferred until the exact phase that requires them**.

---

## Phase Overview

| Phase | Name | Primary Output | External / Operator Actions Required |
| :--- | :--- | :--- | :--- |
| **0** | Repository, Toolchain & Config Foundation | Passing `make check`, git repo, config loader, logging, CLI skeleton | Confirm Python version parity (`3.14` vs `3.12`/`3.13`); `git init` |
| **1** | Pure Domain Core (`bot.domain`) | Zero-I/O `Decimal` models, precision math, order state machine, portfolio ledger | None |
| **2** | Market Data Pipeline & Storage (`bot.data`) | `CcxtMarketDataAdapter`, candle validator, Parquet store, `bot data sync` | Public internet access (no API keys) |
| **3** | Strategy & Risk Engine (`bot.strategy`, `bot.risk`) | Donchian + EMA signals, ATR sizing, Chandelier stop, circuit breakers | None |
| **4** | Backtesting & Validation (`bot.backtest`) | Shared-logic simulator, cost model, OOS/walk-forward, `bot backtest` | Review & approve validation gate report |
| **5** | Persistence, OMS & Live Adapter (`bot.execution`, `bot.adapters`) | SQLite WAL repo, idempotent OMS, `reconcile()`, `CcxtExchangePort` | Optional: Bybit Testnet keys for live-sandbox smoke test |
| **6** | Daemon Loop, Alerts & Chaos Drills (`bot.runtime`, `tests/drills`) | Bar-aligned runner, PID lock, crash recovery, alerts, 6 failure drills | Telegram/Discord webhook for alert verification |
| **7** | Shadow / Paper Burn-In (14–30 Days) | Continuous live-data shadow run + reconciliation & slippage audit | Always-on host + alert channel; sign off burn-in |
| **8** | Production Ops, Micro-Live & Scale-Up | Linux VPS + `systemd` + NTP + backups + runbooks; 10% → 100% live capital | VPS, Spot-only IP-whitelisted Bybit subaccount keys, micro-live funding |

---

## Phase 0 — Repository, Toolchain & Config Foundation

**Goal:** Ensure a green CI baseline (`make check`), deterministic configuration loading, structured logging, and a runnable CLI entrypoint before writing trading logic.

### Deliverables
1. **Toolchain & Repo Hygiene:**
   * Verify `make check` (`ruff check`, `ruff format --check`, `mypy`, `pytest`) passes cleanly with zero errors.
   * Initialize Git repository (`git init`) and install `pre-commit` hooks (`commit` + `pre-push`).
   * Clean up exploratory probe in [src/bot/main.py](../src/bot/main.py) (move/replace with clean package entrypoint once CLI exists).
2. **Configuration System (`bot.config`):**
   * Define frozen Pydantic v2 models (`extra="forbid"`) covering exchange, universe, strategy parameters, risk limits, execution collars/TTLs, data paths, and alerting settings.
   * Enforce strict validation bounds (e.g., `0 < risk_per_trade_pct <= 0.05`, `0 < max_drawdown_pct <= 0.50`, `warmup_bars >= 200`).
   * Create layered config files: `config/base.toml`, `config/backtest.toml`, `config/shadow.toml`, `config/live.toml`.
   * Implement deterministic canonical JSON serialization + `SHA-256` `config_hash` generation.
   * Load secrets strictly from environment variables / `.env` via `pydantic-settings` (or explicit env lookup) — never inside `.toml` files.
3. **Structured Logging (`bot.logging`):**
   * Configure `structlog` with UTC ISO-8601 timestamps, JSON file sink (`logs/bot.jsonl` with rotation), readable console renderer for interactive CLI, and a secret-redaction processor (`apiKey`, `secret`, `password`, `token`, `signature`).
4. **CLI Skeleton (`bot.cli`):**
   * Wire `bot = "bot.cli:app"` in `pyproject.toml` using `typer` with stub subcommands (`data`, `backtest`, `run`, `status`, `reconcile`, `flatten`, `export-ledger`).

### Tests & Verification
* `make check` exits `0`.
* Unit tests in `tests/unit/test_config.py` verifying unknown keys fail, out-of-bounds risk params fail, `config_hash` is deterministic, and log redactor masks secrets.

### Exit Gate
* `make check` passes cleanly; `uv run bot --help` prints all subcommands; `config_hash` verified deterministic.

### Operator Actions Required Now
* Confirm whether target production deployment will run Python `3.14` (currently in `.python-version`) or `3.12`/`3.13`.
* Run `git init` and `uv run pre-commit install` (when ready to begin tracking commits).

---

## Phase 1 — Pure Domain Core (`bot.domain`)

**Goal:** Build the zero-I/O, strictly typed (`mypy` strict) core financial types, `Decimal` math, exchange quantization rules, order state machine, and portfolio accounting ledger.

### Deliverables
1. **Primitives & Value Objects (`bot.domain.models`):**
   * `Symbol` (validated `BASE/QUOTE`), `Timeframe` (`"4h"`), `Side` (`BUY`, `SELL`), `OrderType` (`LIMIT`, `MARKET`), `TimeInForce` (`GTC`, `IOC`).
   * `Candle` (immutable: UTC open `timestamp`, `open`, `high`, `low`, `close`, `volume` with construction invariants: `ts.tzinfo == UTC`, `high >= max(open, close)`, `low <= min(open, close)`, `low > 0`, `volume >= 0`).
   * `MarketRules` (`step_size: Decimal`, `tick_size: Decimal`, `min_amount: Decimal`, `min_cost: Decimal`, `active: bool`).
2. **Precision & Quantization (`bot.domain.precision`):**
   * `floor_to_step(value: Decimal, step: Decimal) -> Decimal` (strict `ROUND_DOWN`).
   * `quantize_price(price: Decimal, tick: Decimal, side: Side) -> Decimal`.
   * `validate_order_filters(qty: Decimal, price: Decimal, rules: MarketRules, cost_margin: Decimal = Decimal("1.05")) -> ValidationResult` checking `qty >= min_amount` and `qty * price >= min_cost * cost_margin`.
3. **Order Lifecycle & Idempotency (`bot.domain.orders`):**
   * `OrderStatus` enum: `CREATED`, `SUBMITTING`, `OPEN`, `PARTIALLY_FILLED`, `FILLED`, `CANCELED`, `REJECTED`, `EXPIRED`, `UNKNOWN_NEEDS_RECONCILE`.
   * Explicit transition table `ALLOWED_TRANSITIONS` + `Order.transition(...)` raising `InvalidOrderTransitionError` on illegal jumps.
   * Deterministic `make_client_order_id(mode, symbol, bar_ts, side, seq) -> str` guaranteed within exchange character limits (≤ 36 chars, alphanumeric + `-`/`_`).
   * `Fill` record capturing `fill_id`, `qty`, `price`, `fee_amount`, `fee_asset`, `ts`.
4. **Portfolio & Dust Accounting (`bot.domain.portfolio`):**
   * `Position` (`symbol`, `qty`, `avg_entry_price`, `stop_price`, `highest_close`, `opened_at`, `last_stop_exit_bar_ts`).
   * `PortfolioState` tracking `cash_usdt`, `reserved_usdt`, `positions`, `dust_balances`, `equity_hwm`, `daily_start_equity`.
   * Exact fee-aware fill application: handles fees deducted in **base asset** (spot buys) vs. **quote asset** (spot sells), and automatically reclassifies residuals `< min_amount` or `< min_cost` as `DUST` (marking logical position closed).
   * `compute_equity(mark_prices: dict[Symbol, Decimal]) -> Decimal`.

### Tests & Verification (`tests/unit/`)
* `hypothesis` property tests:
  * `floor_to_step` never rounds up (`result <= value`) and is always an exact integer multiple of `step`.
  * Applying arbitrary valid sequences of buy/sell fills conserves `cash + position_value + cumulative_fees == initial_cash` (at constant mark price) with zero `Decimal` drift.
  * Random illegal state transitions always raise `InvalidOrderTransitionError`.
* Unit tests for base-fee deduction on buys and dust reclassification edge cases.

### Exit Gate
* `bot.domain.*` has **zero** imports from `ccxt`, `pandas`, `sqlite3`, `httpx`, or filesystem I/O; strict `mypy` passes; `bot.domain` test coverage `>= 95%`.

### Operator Actions Required
* None.

---

## Phase 2 — Market Data Pipeline & Storage (`bot.data`)

**Goal:** Reliably ingest, validate, store, and serve UTC-aligned OHLCV history and live order-book/ticker quotes without lookahead bias or silent gap corruption.

### Deliverables
1. **Ports & Interfaces (`bot.data.ports`):**
   * `MarketDataPort` protocol: `load_markets()`, `fetch_ohlcv(symbol, timeframe, since_ms, limit)`, `fetch_order_book(symbol, limit=5)`, `fetch_ticker(symbol)`.
2. **Candle Validation & Bar-Clock Semantics (`bot.data.validation`):**
   * `is_bar_closed(bar_open_ts: datetime, timeframe: Timeframe, now_utc: datetime, grace_seconds: int = 5) -> bool`.
   * `validate_ohlcv_frame(df: pd.DataFrame, timeframe: Timeframe) -> ValidationReport`: checks strictly monotonic UTC timestamps, zero duplicates, expected `4h` step alignment, OHLC integrity, no `NaN`/non-positive prices, and explicitly enumerates missing gaps (never silently forward-filling).
3. **Parquet Store (`bot.data.storage`):**
   * Save immutable raw exchange chunks under `data/raw/{exchange}/{symbol}_{tf}.parquet` and validated deduplicated series under `data/curated/{exchange}/{symbol}_{tf}.parquet`.
   * Support incremental append/upsert without rewriting corrupt history.
4. **Live CCXT Adapter (`bot.adapters.ccxt_market_data`):**
   * Wrap `ccxt.bybit({"enableRateLimit": True})` with exponential backoff + jitter (max 3 retries on transient network/429/5xx errors).
   * Paginated historical sync respecting exchange limits (`since` cursor advancement, stopping before unclosed current bar).
5. **CLI Command:**
   * `bot data sync --symbols BTC/USDT,ETH/USDT --timeframe 4h --since 2020-01-01` syncing and validating historical OHLCV data locally.

### Tests & Verification
* **Unit:** Gap detection, unclosed-bar filtering, `5s` grace boundary tests, corrupt OHLC rejection.
* **Integration (`tests/integration/`):** Replay recorded Bybit JSON payloads through `CcxtMarketDataAdapter` -> `validate_ohlcv_frame` -> `ParquetCandleStore` round-trip.
* **Manual Network Smoke Test (`@pytest.mark.network`):** Fetch 10 live `4h` candles + market rules for `BTC/USDT` and `ETH/USDT` on Bybit.

### Exit Gate
* `bot data sync` downloads and validates full `2020-01-01` → present `4h` history for `BTC/USDT` and `ETH/USDT` into `data/curated/` with documented gap report (zero unvalidated gaps in active trading window).

### Operator Actions Required
* Standard internet access to public Bybit REST endpoints (no account or API keys needed).

---

## Phase 3 — Strategy & Risk Engine (`bot.strategy`, `bot.risk`)

**Goal:** Implement exact deterministic signal generation, lookahead-proof market views, ATR sizing, Chandelier trailing stops, and portfolio circuit breakers.

### Deliverables
1. **Lookahead-Proof View (`bot.strategy.view`):**
   * `MarketView` wrapping historical candles up to `decision_bar_ts` (`ts <= decision_bar_ts` strictly enforced; accessing future bars is structurally impossible).
2. **Indicators (`bot.strategy.indicators`):**
   * `ema(series, period)` (standard recursive EMA, matching `pandas.Series.ewm(span=period, adjust=False)`).
   * `atr(high, low, close, period=14)` (explicit **Wilder's RMA** smoothing—documented and pinned so backtest & live match identically).
   * `donchian_upper(high, period=20)` & `donchian_lower(low, period=10)` computed strictly over `[t - period : t - 1]` (excluding bar `t` itself).
3. **Strategy (`bot.strategy.trend`):**
   * `TrendFollowingStrategy.evaluate(views: dict[Symbol, MarketView], portfolio: PortfolioState, bar_ts: datetime) -> list[TradeSignal]`:
     * Enforce `len(bars) >= 250` warmup.
     * **Exit signals (first priority):** `close[t] < min(low[t-10 : t-1])` OR `close[t] <= position.stop_price`.
     * **Entry signals:** flat position, cooldown elapsed (`bars_since_stop_exit >= 3`), `close[t] > max(high[t-20 : t-1])`, `EMA50[t] > EMA200[t]`.
     * **Priority ranking:** sort entry candidates descending by `(close - EMA50) / ATR14`, tie-break ascending by `symbol`.
4. **Risk Manager (`bot.risk.manager`):**
   * **ATR Sizing:** `risk_budget = equity * Decimal("0.01")`; `stop_distance = Decimal("2.5") * atr14`; `raw_qty = risk_budget / stop_distance`.
   * **Exposure Caps:** cap notional at `50%` of equity; cap total deployed capital at `95%` (preserve `5%` USDT buffer); max `2` concurrent positions.
   * **Quantization:** `FLOOR` qty to `step_size`, check `min_amount` and `min_cost * 1.05`.
   * **Trailing Stop Update:** `new_stop = max(prev_stop, highest_close_since_entry - Decimal("3.0") * atr14)` (monotonically non-decreasing).
   * **Pre-Trade Liquidity & Sanity Guard:** reject entry if `(ask - bid) / mid > 0.003` (`30 bps`) or `abs(live_mid - bar_close) / bar_close > 0.015` (`1.5%`).
   * **Circuit Breakers:** daily loss `<= -3.0%` pauses new entries until `00:00 UTC`; rolling drawdown `<= -15.0%` from HWM triggers `KILL_SWITCH` (flatten all + halt); `5` consecutive exchange rejections trigger halt.

### Tests & Verification
* **Lookahead invariance test:** truncating future data after `t` produces bit-for-bit identical signals/indicators at `t`.
* **`hypothesis` tests:** position notional never exceeds `50%` equity or `free_cash - 5% buffer`; Chandelier stop never moves downward; quantized qty never fails `step_size` or `min_cost`.
* **Unit tests:** every circuit breaker boundary (`-2.99%` vs `-3.00%` daily, `-15.0%` HWM, `3`-bar cooldown, tie-breaking order).

### Exit Gate
* `bot.strategy.*` and `bot.risk.*` pass strict `mypy`, achieve `>= 95%` unit coverage, and contain zero live network/DB dependencies.

### Operator Actions Required
* None.

---

## Phase 4 — Backtesting Engine & Strategy Validation (`bot.backtest`)

**Goal:** Validate the exact production `Strategy` + `RiskManager` + `Portfolio` code over multi-year historical data with realistic friction, and pass quantitative promotion gates before building live execution machinery.

### Deliverables
1. **Simulated Exchange (`bot.backtest.simulator`):**
   * Implements `SimulatedExchangePort` driven bar-by-bar over `data/curated/` Parquet data.
   * Uses the **exact** `TrendFollowingStrategy`, `RiskManager`, `MarketRules` quantization, and `PortfolioState` fee/dust accounting.
   * **Execution model:**
     * Entry / bar-close exits fill at next-bar `open` (or bar `close` if configured, **default: next-bar `open`**) adjusted for `5 bps` slippage + `10 bps` taker fee (`15 bps` one-way).
     * **Conservative intrabar stop fill:** if bar `low <= stop_price`, fill at `min(open, stop_price) * (1 - 0.0005)` minus `10 bps` fee.
2. **Metrics & Reporting (`bot.backtest.metrics`, `bot.backtest.report`):**
   * Compute CAGR, annualized Sharpe, Sortino, Calmar, Max Drawdown (`%` and duration), Profit Factor, Win Rate, Expectancy per trade, Total Trades, % Time in Market, and **50/50 BTC+ETH Buy-and-Hold** benchmark comparison.
   * Export trades CSV, equity curve Parquet, and Markdown summary report under `runs/backtest_{timestamp}/`.
3. **Robustness & Validation Suite (`bot.backtest.validation`):**
   * **In-Sample / Out-of-Sample Split:** 2020–2023 IS vs. 2024–present OOS.
   * **Rolling Walk-Forward Evaluation** across multi-year windows.
   * **±20% Parameter Sensitivity Matrix** (Donchian entry `16–24`, exit `8–12`, EMA `40–60` / `160–240`, ATR stop `2.0–3.0`) verifying a broad performance plateau rather than an overfit spike.
4. **CLI Command:**
   * `bot backtest --config config/backtest.toml --out runs/...`

### Tests & Verification
* Toy synthetic dataset tests with hand-calculated expected PnL, fees, stop fills, and drawdowns matching to the exact cent (`Decimal`).
* Multi-symbol replay test ensuring deterministic identical outputs across repeated runs (`seed`/order-independent).

### Exit Gate (Hard Promotion Gate)
* OOS Sharpe ≥ `1.0`, Profit Factor ≥ `1.3`, Max Drawdown ≤ `25%`, Calmar beats 50/50 Buy-and-Hold, ≥ `100` closed trades, and parameter sensitivity shows a stable plateau.
* *(If the strategy fails this gate, revise/tune strategy rules in Phase 3–4 before proceeding to Phase 5.)*

### Operator Actions Required
* Review the generated backtest & sensitivity report and explicitly sign off before moving to live OMS engineering.

---

## Phase 5 — Persistence, OMS & Live Exchange Adapter (`bot.storage`, `bot.execution`, `bot.adapters`)

**Goal:** Build crash-safe SQLite state persistence, idempotent order execution, and exchange reconciliation so no network timeout or restart can double-buy or lose track of a position.

### Deliverables
1. **SQLite Repository (`bot.storage.sqlite`):**
   * Enable `PRAGMA journal_mode=WAL`, `PRAGMA foreign_keys=ON`, `BEGIN IMMEDIATE` write transactions, and versioned SQL migrations (`migrations/001_init.sql`).
   * Implement the 6 schema tables from `SPECIFICATION.md` §9.4: `runs`, `orders`, `fills`, `positions`, `equity_snapshots`, `system_flags`.
2. **Execution Engine / OMS (`bot.execution.oms`):**
   * **Write-ahead intent:** persist `Order` as `CREATED` in SQLite before touching the exchange.
   * **Marketable limit pricing:** query live order book (`best_ask * 1.002` for buys, `best_bid * 0.998` for sells), quantized to `tick_size`.
   * **Order monitoring loop:** poll every `2s` up to `15s` TTL; cancel unfilled remainder via `cancel_order`; transition cleanly through `PARTIALLY_FILLED` / `FILLED` / `CANCELED`.
   * **Idempotent timeout recovery:** if `create_order` raises `RequestTimeout` or ambiguous network error, transition to `UNKNOWN_NEEDS_RECONCILE` and query `fetch_order` / `fetch_open_orders` by `clientOrderId` before ever attempting another submission.
   * **Actual fee & net-qty accounting:** parse exchange `fills`/`trades` to record exact fee asset/amount and update `Position` with true net wallet balance.
3. **Reconciliation Engine (`bot.execution.reconcile`):**
   * Compare SQLite open orders & `Position.qty` against live exchange `fetch_open_orders()` and `fetch_balance()`.
   * Resolve any `UNKNOWN_NEEDS_RECONCILE` / `SUBMITTING` / `OPEN` orders; if spot balance diverges from local `Position.qty` by `> min_amount` (excluding tracked `DUST`), set `reconciliation_halted` flag, log `RECONCILIATION_MISMATCH`, and block new entries.
4. **Live Exchange Port (`bot.adapters.ccxt_exchange`):**
   * Implement `ExchangePort` wrapping `ccxt.bybit` with `enableRateLimit: True`, `24h` `load_markets()` refresh, retry/backoff strictly on idempotent read/cancel methods, and stablecoin depeg / symbol active check (`USDC/USDT` or reference check `<= 2%` deviation).
5. **CLI Commands:**
   * `bot reconcile --config ...`
   * `bot status --config ...`
   * `bot flatten --config ... --confirm` (cancels all open orders and submits market/wide-collar sells for all non-dust positions).

### Tests & Verification
* **Integration (`tests/integration/`):** Full OMS lifecycle against a stateful mock `ExchangePort` + real temp SQLite DB (full fill, partial fill + cancel, exchange rejection, net base-fee deduction).
* **Optional Network Test (`@pytest.mark.network`):** Auth check + read-only `fetch_balance()` / `fetch_open_orders()` (and optional tiny limit-cancel order) on **Bybit Testnet**.

### Exit Gate
* `make check` passes; all OMS + SQLite integration tests pass; `reconcile()` cleanly detects injected balance discrepancies and halts entries.

### Operator Actions Required
* **Optional:** Create Bybit **Testnet** API keys (read + spot trade) if running the `@pytest.mark.network` testnet smoke test. *(Mainnet keys still NOT needed yet.)*

---

## Phase 6 — Runtime Daemon, Crash Recovery, Alerts & Chaos Drills (`bot.runtime`, `tests/drills`)

**Goal:** Assemble the autonomous production loop with single-instance locking, crash recovery, real-time notifications, audit exports, and prove resilience under simulated failures.

### Deliverables
1. **Runtime Loop & Locking (`bot.runtime.runner`):**
   * Acquire exclusive OS PID/file lock on startup (abort immediately if another instance holds the lock).
   * Startup sequence: load config (`config_hash`) → init SQLite → check `kill_switch_active` flag → run `reconcile()` → evaluate missed bar only if `< 15 min` past close (entries) / always check stops & exits.
   * Main scheduler: sleep aligned to next `4h` UTC boundary + `5s` grace delay, waking every `60s` to emit heartbeat, check emergency stop-loss breaches (`> 1.5x` initial stop distance intrabar), and handle graceful `SIGINT`/`SIGTERM`.
2. **Shadow Mode Adapter (`bot.adapters.shadow_exchange`):**
   * Uses live `CcxtMarketDataAdapter` (`4h` candles + real-time order book bid/ask) paired with `SimulatedExchangePort` + real SQLite persistence so shadow mode exercises the exact runtime loop and OMS code paths without sending real orders.
3. **Notifications & Heartbeats (`bot.alerts.notifier`):**
   * Async-safe/timeout-bounded `httpx` client for Telegram Bot API / Discord Webhook (`5s` timeout; notification failures never crash the trading loop).
   * Severity routing: `INFO` (fills, bar summary), `WARNING` (data gap, spread guard skip, API retries), `CRITICAL` (reconciliation mismatch, daily limit, kill-switch, unhandled crash).
   * Optional dead-man's-switch HTTP ping on every `4h` heartbeat.
4. **Execution Analytics & Ledger Export (`bot.cli`):**
   * Log `implementation_shortfall_bps` (`avg_fill_price` vs. signal `bar_close` / `mid`) on every filled order.
   * Implement `bot export-ledger --format csv --out ...` joining `runs`, `orders`, `fills`, and `equity_snapshots`.
5. **Chaos & Failure Drills (`tests/drills/`):**
   * Automated test drills reproducing all 6 failure scenarios:
     1. Network `RequestTimeout` on `create_order` when the exchange *did* accept the order → verify reconcile recovers without double-buy.
     2. Partial fill leaving residual below `min_cost` → verify `DUST` classification and zero infinite retry loops.
     3. Exchange `429` rate limit / `503` maintenance → verify backoff & clean skip/retry behavior.
     4. Simulated process kill immediately after `CREATED` SQLite write before API call → verify clean startup recovery.
     5. Missing/stale `4h` candle gap → verify no forward-fill, entries skipped, alert emitted.
     6. `-15.0%` drawdown breach → verify `flatten()` executes, `kill_switch_active` persists across restart, and bot refuses to trade until cleared.
6. **CLI Command:**
   * `bot run --mode shadow|live --config ...`

### Tests & Verification
* `make check` passes including all 6 chaos drills in `tests/drills/`.
* `pip-audit` reports zero known high/critical dependency vulnerabilities.

### Exit Gate
* All 6 chaos drills pass reproducibly; `bot run --mode shadow` runs cleanly through multiple `4h` bar cycles locally with alerts firing as configured.

### Operator Actions Required
* Create a Telegram bot/chat ID or Discord webhook URL and place it in `.env` to verify real-time alerts during shadow mode.

---

## Phase 7 — Shadow / Paper Trading Burn-In (14–30 Days)

**Goal:** Prove end-to-end operational stability on live mainnet market data with zero capital at risk before putting real funds on the line.

### Deliverables
1. Run `bot run --mode shadow --config config/shadow.toml` continuously for **14–30 days**.
2. Monitor every `4h` heartbeat, data sync reliability, spread-guard skips, and simulated fills against live order-book quotes.
3. Run a Shadow-vs-Backtest parity comparison at the end of the burn-in window (verifying identical signals on the exact same `4h` candles over those 14–30 days).

### Acceptance Gate (Shadow → Micro-Live)
* **0** unhandled exceptions or process crashes.
* **100%** of `4h` bar closes processed within expected latency (`< 30s` past bar close).
* **100%** SQLite state & ledger consistency (`bot reconcile` reports zero drift).
* Shadow signals match a fresh `bot backtest` over the exact same burn-in dates **100%**.
* Simulated slippage from live order-book snapshots averages within `<= 2x` of the backtest `5 bps` model (or backtest assumption adjusted upward and re-validated if consistently wider).

### Operator Actions Required
* Keep shadow process running on an always-on machine (or early VPS) with alert channel active; review and sign off on the burn-in parity audit.

---

## Phase 8 — Production Infrastructure, Micro-Live & Scaled Rollout

**Goal:** Deploy to hardened production infrastructure, validate real exchange mechanics with minimal capital, and scale up only after live parity is proven.

### Deliverables
1. **Infrastructure Provisioning:**
   * Dedicated Linux VPS (1–2 vCPU, 1–2 GB RAM) in a legally permitted, low-latency region.
   * Configure `chrony` / `systemd-timesyncd` NTP (`clock drift < 500ms`).
   * Create `systemd` unit (`/etc/systemd/system/tradingbot.service`) with `Restart=on-failure`, `RestartSec=10`, dedicated non-root user, and log directory permissions.
   * Configure daily automated encrypted off-host backup of SQLite DB (`sqlite3 ... ".backup ..."`).
2. **Operational Runbooks (`docs/RUNBOOKS.md`):**
   * Step-by-step procedures for Emergency Flatten & Key Revoke, Reconciliation Mismatch Recovery, API Key Rotation, Kill-Switch Reset, and Between-Bar Upgrades.
3. **Stage 8A — Micro-Live Burn-In (30 Days at 10% Capital):**
   * Run `bot run --mode live --config config/live.toml` funded with **10% of target capital** (ensuring position sizes remain comfortably above Bybit `min_cost`).
   * Verify real exchange fee deductions, `implementation_shortfall_bps`, `clientOrderId` tracking, and `bot export-ledger`.
   * Perform one live dry-run of `bot status`, `bot reconcile`, and a planned off-bar restart.
4. **Stage 8B — Full Production Rollout (100% Capital):**
   * Once 30 days of Micro-Live matches Shadow/Backtest expectations with zero reconciliation or OMS defects, fund the dedicated Spot subaccount to 100% target capital (no code change needed—ATR sizing scales automatically from equity).

### Exit Gate
* NTP drift verified `< 500ms`; `systemd` restart tested; backup restore tested on a separate DB copy; 30-day micro-live audit signed off before scaling capital.

### Operator Actions Required (at Phase 8 Entry)
* Provision Linux VPS and off-host backup bucket/storage.
* Create dedicated Bybit Spot-only subaccount, generate **Spot Trade + Read ONLY** API keys (Withdrawals & Transfers **disabled**), bind to VPS static IP, and store in `.env` (`chmod 600`).
* Fund subaccount with initial 10% micro-live capital (and later 100% upon Stage 8A sign-off).
