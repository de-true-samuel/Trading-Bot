# Python Trading Bot — Complete Engineering & Trading Specification

> **Purpose of this document:** Enumerate **every decision, rule, boundary condition, schema, failure mode, and operational requirement** that must be concluded before writing production code—so there are zero vague assumptions left to guesswork.
>
> Where applicable, each item includes a **Default Choice** and **Reason**. Several defaults align with the baseline already scaffolded in [pyproject.toml](../pyproject.toml) (Python 3.12+, `ccxt`, `pydantic`, `pyarrow`, `structlog`, `typer`, `httpx`, `pytest`, `hypothesis`, strict `mypy`, UTC-only `ruff` rules) and the exploratory probe in [src/bot/main.py](../src/bot/main.py) (`bybit`, `BTC/USDT`, `ETH/USDT`, `4h`). Every default can be overridden prior to implementation.

---

## Table of Contents

1. [Product Scope, Goals & Non-Goals](#1-product-scope-goals--non-goals)
2. [Market, Venue & Universe Specification](#2-market-venue--universe-specification)
3. [Strategy & Signal Specification](#3-strategy--signal-specification)
4. [Position Sizing, Portfolio Construction & Risk Management](#4-position-sizing-portfolio-construction--risk-management)
5. [Market Data Pipeline & Storage](#5-market-data-pipeline--storage)
6. [Execution Engine & Order Management System (OMS)](#6-execution-engine--order-management-system-oms)
7. [Backtesting, Simulation & Promotion Gates](#7-backtesting-simulation--promotion-gates)
8. [Software Architecture, Tech Stack & Precision Rules](#8-software-architecture-tech-stack--precision-rules)
9. [Configuration, State Persistence & Crash Recovery](#9-configuration-state-persistence--crash-recovery)
10. [Testing, Verification & Chaos Drills](#10-testing-verification--chaos-drills)
11. [Observability, Alerting & Audit Ledger](#11-observability-alerting--audit-ledger)
12. [Security, Infrastructure & Operations](#12-security-infrastructure--operations)
13. [Pre-Build Sign-Off Checklist](#13-pre-build-sign-off-checklist)

---

## 1. Product Scope, Goals & Non-Goals

| Item | What Must Be Specified | Default Choice | Reason |
| :--- | :--- | :--- | :--- |
| **1.1 Strategy Style & Direction** | Market thesis, holding horizon, and directional permission (long-only vs. long/short). | **Long-only trend-following**, medium-term swing (days to weeks). | Avoids short-borrow fees, funding-rate drag, margin liquidation risk, and short-squeeze tail events while matching `pyproject.toml`'s scope. |
| **1.2 Instrument / Market Type** | Spot, margin, perpetual futures, dated futures, or options. | **Crypto Spot** (1x unleveraged). | Eliminates liquidation risk, negative funding bleed, and margin-call state complexity; simplifies accounting and risk math. |
| **1.3 Latency Tier** | High-frequency (microseconds), intraday scalping (seconds), or bar-based systematic (minutes/hours). | **Low-frequency bar-close** (`4h` candles). | Python + REST/CCXT is completely sufficient at 4-hour intervals; eliminates co-location, tick-race, and HFT infrastructure overhead. |
| **1.4 Target Return & Risk Budget** | Primary optimization objective (CAGR, Sharpe, Sortino, Calmar) and maximum acceptable drawdown. | **Calmar / risk-adjusted growth**; target max historical/live drawdown **≤ 20%**; annual volatility cap **~25%**. | Crypto spot is volatile; capping drawdown preserves compounding and prevents emotional kill-switch overrides. |
| **1.5 Benchmark** | Baseline against which strategy value-add is measured. | **50/50 BTC/USDT & ETH/USDT buy-and-hold** (and 100% USDT risk-free cash). | Trend-following should capture upside trends while sitting in cash during prolonged crypto winters, beating buy-and-hold on drawdown and Sortino. |
| **1.6 Explicit Non-Goals (v1)** | Features explicitly excluded from v1 to prevent scope creep. | **No web dashboard UI, no ML/LLM alpha, no cross-exchange arbitrage, no leverage/margin, no sub-minute tick execution.** | Keeps the codebase small, deterministic, testable, and auditable from day one. |

---

## 2. Market, Venue & Universe Specification

| Item | What Must Be Specified | Default Choice | Reason |
| :--- | :--- | :--- | :--- |
| **2.1 Primary Exchange / Broker** | Exact venue, API version, and abstraction layer. | **Bybit Spot** via **`ccxt` (`ccxt.bybit`)** behind an internal `ExchangePort` interface. | Matches `main.py`; Bybit offers deep spot liquidity, clean APIs, and testnet support. Wrapping `ccxt` in a port keeps exchange quirks isolated. |
| **2.2 Account Isolation** | Main account vs. dedicated subaccount; shared vs. isolated wallet. | **Dedicated Spot-only Subaccount** reserved exclusively for this bot. | Prevents manual trades or other bots from corrupting position reconciliation, balance checks, and PnL attribution. |
| **2.3 Quote Currency** | Base accounting currency for cash, equity, and PnL. | **USDT** (single quote currency). | Deepest spot order books on Bybit, simplifies portfolio valuation (no multi-FX conversion risk). |
| **2.4 Trading Universe** | Fixed whitelist vs. dynamic top-N screener; exact symbols; criteria for inclusion/exclusion. | **Static whitelist: `["BTC/USDT", "ETH/USDT"]`** for v1. | Eliminates survivorship bias in backtests, avoids illiquid altcoin slippage traps, and ensures reliable historical OHLCV depth. |
| **2.5 Universe Lifecycle Rules** | What happens if an exchange halts, renames, or announces delisting of a pair, or if quote stablecoin depegs. | **Halt new entries** if stablecoin depegs > **2%** from `$1.00` (via external reference or USDC/USDT check) or pair status != active; **market-exit** on delisting notice. | Protects capital from catastrophic structural events that price indicators alone do not anticipate. |
| **2.6 Trading Calendar & Sessions** | 24/7 continuous vs. equity market hours, holiday/maintenance handling. | **24/7/365 continuous**, pausing order submission only during exchange maintenance windows. | Crypto spot trades continuously; no market open/close auction gaps, though weekend liquidity can be thinner. |

---

## 3. Strategy & Signal Specification

> **Rule:** Every rule below must be expressible as a pure deterministic function of closed historical data up to timestamp `t` and current portfolio state—zero human discretion.

| Item | What Must Be Specified | Default Choice | Reason |
| :--- | :--- | :--- | :--- |
| **3.1 Primary Timeframe** | Candle interval used for signal evaluation. | **`4h` (4-hour UTC-aligned candles)** closing at `00:00`, `04:00`, `08:00`, `12:00`, `16:00`, `20:00 UTC`. | Balances trend responsiveness with low fee drag and negligible sensitivity to minor execution latency. |
| **3.2 Evaluation Timing** | Tick/intrabar evaluation vs. strictly on bar close. | **Strictly on closed bars** (evaluate bar `[t - 4h, t)` only after `t + grace_delay`). | Eliminates repainting signals, matches backtest bar-close assumptions, and cuts noise trades dramatically. |
| **3.3 Entry Signal Definition** | Exact mathematical formula and boolean conditions to open a long position. | **Donchian Channel Breakout + EMA Trend Alignment:**<br>1. `close[t] > max(high[t-20 : t-1])` (20-bar Donchian upper breakout, ~3.3 days)<br>2. `EMA(close, 50)[t] > EMA(close, 200)[t]` (macro uptrend filter)<br>3. `position == 0` (no pyramiding in v1). | Classic, non-overfit trend-following rule with only a few structural parameters; avoids buying counter-trend dead-cat bounces. |
| **3.4 Exit Signal Definition** | Exact conditions to exit a position (signal exit vs. stop exit). | **Exit on whichever triggers first:**<br>1. **Trend exit (bar close):** `close[t] < min(low[t-10 : t-1])` (10-bar Donchian lower channel)<br>2. **Trailing / Hard stop:** ATR-based trailing stop (see §4.3). | Asymmetric 20-bar entry / 10-bar exit lets winners run while cutting failed breakouts cleanly. |
| **3.5 Warmup Period** | Minimum number of valid closed bars required before signals can fire. | **`250` closed bars** (~41.6 days on `4h`) so `EMA(200)` stabilizes. | Prevents distorted early EMA values from triggering false trades on startup or backtest start. |
| **3.6 Signal Priority & Tie-Breaking** | When multiple assets trigger entry simultaneously and cash is insufficient for all, which asset wins? | Rank candidates by **highest normalized momentum** (`(close - EMA50) / ATR14`), tie-break **lexicographically by symbol** (`BTC/USDT` before `ETH/USDT`). | Deterministic tie-breaking ensures exact reproducibility between backtest and live runs. |
| **3.7 Re-entry / Cooldown Rule** | Can the bot re-enter the same symbol immediately on the bar after stopping out? | **Minimum cooldown of `3` bars (12 hours)** on the same symbol after a stop-loss exit. | Prevents whipsaw churn in choppy sideways ranges right around a breakout level. |
| **3.8 Pyramiding / Scaling** | Whether adding to winning positions or scaling out in tranches is allowed. | **Disabled in v1** (binary state per symbol: flat or 1 full sized position). | Keeps OMS state, average-entry cost basis, and partial-exit edge cases dramatically simpler. |

---

## 4. Position Sizing, Portfolio Construction & Risk Management

| Item | What Must Be Specified | Default Choice | Reason |
| :--- | :--- | :--- | :--- |
| **4.1 Sizing Model** | Fixed dollar, fixed % of equity, Kelly, or volatility-normalized (risk-parity / ATR). | **ATR-Volatility Risk Sizing:**<br>`risk_budget = equity * risk_per_trade_pct` (`1.0%`)<br>`stop_distance = atr_stop_mult * ATR(14)` (`2.5 * ATR(14)`)<br>`raw_qty = risk_budget / stop_distance` | Normalizes risk across assets of differing volatility (BTC vs. ETH) and across quiet vs. turbulent regimes. |
| **4.2 Equity Definition** | How total account equity is computed for sizing. | **Mark-to-market equity:** `free_USDT + reserved_USDT + sum(base_qty * last_closed_bar_close)` (using conservative bid/close valuation). | Reflects true current capital rather than stale initial capital, enabling geometric compounding and automatic de-risking in drawdowns. |
| **4.3 Initial & Trailing Stop-Loss** | Exact stop formula, whether stop trails only upward, and how it is executed. | **Initial stop:** `entry_price - 2.5 * ATR(14)` at entry.<br>**Chandelier Trailing Stop:** `max(prev_stop, highest_close_since_entry - 3.0 * ATR(14))` (monotonically non-decreasing).<br>**Execution:** Evaluated at each `4h` bar close AND monitored intrabar via protective stop-limit/polling guard if catastrophic drop > `1.5x` initial stop distance occurs. | Avoids getting wicked out by normal intrabar noise while bounding catastrophic gap/crash risk. *(Note: must decide explicitly whether protective stops sit on-exchange as stop-orders or are software-managed—default: **software-managed at bar close + hard emergency exchange stop-market/limit at 2x risk distance** to survive bot downtime).* |
| **4.4 Take-Profit Targets** | Fixed reward-to-risk target vs. uncapped trend riding. | **None (no fixed TP cap).** Rely on 10-bar low / trailing stop. | Trend-following edge comes from right-tail outliers; capping winners destroys expectancy. |
| **4.5 Max Single-Position Cap** | Upper bound on capital allocated to one symbol regardless of low ATR. | **Max `50%` of total equity** per symbol (`max_position_notional_pct = 0.50`). | Prevents over-concentration during abnormally low volatility when `1% / stop_distance` would imply >100% allocation. |
| **4.6 Max Portfolio Exposure & Cash Buffer** | Maximum capital deployed across all positions; minimum uninvested quote buffer. | **Max `95%` deployed** (always keep **`5%` USDT buffer**); max **`2` concurrent positions** (matches 2-symbol universe). | Cash buffer absorbs fee variations, rounding, and prevents `InsufficientFunds` rejections on market orders. |
| **4.7 Exchange Precision & Minimums** | How raw target quantity/price is quantized to exchange filters (`stepSize`, `tickSize`, `minQty`, `minNotional`). | Always **`FLOOR` (`ROUND_DOWN`) quantity** to `stepSize`; round limit buy prices **`DOWN`** and limit sell prices **`DOWN`** (or to nearest valid `tickSize` respecting side). **Reject entry** if quantized `qty < min_amount` or `qty * price < min_cost * 1.05`. | Rounding up risks `InsufficientFunds` or violating max risk budget; the 5% margin above `min_cost` avoids boundary rejections if price dips slightly before fill. |
| **4.8 Dust Handling** | What happens when a partial fill or fee leaves a residual balance smaller than `min_amount` or `min_cost`. | Track residual below `min_cost` as **`DUST`**, treat position as logically **CLOSED** (`qty_tradable == 0`), do not loop infinitely trying to sell dust; optionally sweep manually/via exchange dust converter. | Without an explicit dust rule, bots enter infinite retry loops failing `minNotional` on every bar. |
| **4.9 Portfolio Circuit Breakers** | Hard automated halts for abnormal losses or market stress. | **1. Daily Loss Limit:** `-3.0%` of start-of-UTC-day equity → halt new entries until next UTC day.<br>**2. Max Drawdown Kill-Switch:** `-15.0%` from equity high-water mark → **flatten all positions + halt bot** until manual operator reset.<br>**3. Consecutive Errors / Losses:** `5` consecutive exchange rejections → halt and alert. | Separates strategy edge from bugs/regime breaks; prevents runaway loss loops during API or strategy malfunction. |
| **4.10 Spread & Slippage Guard** | Pre-trade liquidity sanity check before sending an order. | Abort/defer entry if live `(ask - bid) / mid > 0.003` (`30 bps`) or `abs(live_mid - bar_close) / bar_close > 0.015` (`1.5%`). | Prevents buying into flash spikes or empty order books right at bar close. |

---

## 5. Market Data Pipeline & Storage

| Item | What Must Be Specified | Default Choice | Reason |
| :--- | :--- | :--- | :--- |
| **5.1 Historical & Live Feeds** | Where OHLCV and ticker/orderbook data come from. | **CCXT REST `fetch_ohlcv`** for historical backfill + bar-close polling; **`fetch_ticker` / `fetch_order_book(limit=5)`** immediately before order placement. | For `4h` bars, REST polling is dramatically simpler, stateless, and less error-prone than maintaining long-lived WebSocket subscriptions with reconnect/gap-fill logic. |
| **5.2 Timestamp & Timezone Standard** | Naive vs. aware datetimes, candle timestamp convention (open vs. close). | **Timezone-aware UTC only** (`datetime.timezone.utc`, enforced by `ruff` `DTZ` lint rules). Candle `ts` represents **bar open time** (CCXT standard); bar `[t, t + 4h)` is closed when `now_utc >= t + 4h + 5s`. | Prevents DST bugs, off-by-one bar lookahead bugs, and aligns directly with `pyproject.toml`'s `DTZ` setting. The 5-second grace delay ensures the exchange has finalized the closed candle. |
| **5.3 Candle Schema** | Exact columns, types, and invariants for stored market data. | Columns: `timestamp (int64 UTC ms or datetime64[ns, UTC])`, `open (float64)`, `high (float64)`, `low (float64)`, `close (float64)`, `volume (float64)`.<br>Invariants: strictly monotonic increasing `timestamp`, no duplicates, `high >= max(open, close)`, `low <= min(open, close)`, `low > 0`, `volume >= 0`. | Enforces structural validity before data ever reaches indicators or backtests. |
| **5.4 Missing / Corrupt Data Policy** | What to do on missing candles, zero volume, `NaN`s, or extreme price spikes. | **Do NOT forward-fill missing bars silently in live trading.** If latest expected closed bar is missing after retries (`3` attempts over `30s`), **skip new entries for that bar**, log `DATA_GAP` error, and alert. (Stops/exits can still check live ticker if emergency threshold breached.) In historical ingestion, record gaps explicitly and fail validation if gap > allowed threshold. | Forward-filling creates fake flat candles that corrupt ATR, Donchian channels, and EMAs. |
| **5.5 Local Data Storage** | File format and directory layout for historical datasets. | **Apache Parquet** (`pyarrow` + `pandas`) partitioned by `exchange/symbol/timeframe.parquet` under `data/curated/` (gitignored), with immutable raw downloads in `data/raw/`. | `pyarrow` is already in `pyproject.toml`; Parquet is columnar, typed, compressed, fast to slice, and schema-enforced. |
| **5.6 Lookahead Bias Controls** | Guarantees that indicators and backtests never peek into the future. | Strategy functions receive **strictly sliced arrays `candles[:i+1]`** (or a read-only `MarketView` capped at `decision_ts`); no full-series normalization or centered rolling windows allowed. | Structural isolation prevents accidental lookahead bugs during research and ensures backtest-to-live parity. |

---

## 6. Execution Engine & Order Management System (OMS)

| Item | What Must Be Specified | Default Choice | Reason |
| :--- | :--- | :--- | :--- |
| **6.1 Order Type & Execution Policy** | Market orders vs. Limit orders vs. Post-Only / Limit-chase. | **Marketable Limit Order (IOC or GTC with short TTL):**<br>• **Buy:** Limit at `best_ask * (1 + 0.002)` (`+20 bps` collar)<br>• **Sell:** Limit at `best_bid * (1 - 0.002)` (`-20 bps` collar)<br>• **Emergency flatten / stop:** Market order (or wider `50 bps` collar). | Gives immediate fill probability like a market order while protecting against catastrophic thin-book slippage spikes. |
| **6.2 Time-in-Force & Timeout Policy** | How long an unfilled or partially filled order stays open. | **GTC with `15s` poll/cancel timeout** (poll every `2s` up to `15s`; if still open/unfilled, send `cancel_order` and re-evaluate residual). | `4h` trend signals do not need aggressive chasing across minutes; if missed or partially filled, recording exact actual filled state is safer than hanging stale orders. |
| **6.3 Order State Machine** | Complete set of valid order states and transitions. | States: `CREATED -> SUBMITTING -> OPEN -> PARTIALLY_FILLED -> FILLED`, plus terminal states `CANCELED`, `REJECTED`, `EXPIRED`, `UNKNOWN_NEEDS_RECONCILE`. Invalid transitions raise a domain invariant error. | Makes asynchronous exchange responses, partial fills, and crash states explicit and testable. |
| **6.4 Idempotency & `clientOrderId`** | How duplicate order submissions on network timeout/retry are prevented. | Deterministic `clientOrderId` per intent: e.g., `tb-{run_mode}-{symbol_code}-{bar_ts}-{side}-{attempt_seq}` (within exchange max length, e.g. ≤ 36 chars). Never blindly retry a timed-out `create_order` without first querying `fetch_order` / `fetch_open_orders` by `clientOrderId`. | Network timeouts often happen *after* the exchange accepted the order; querying first prevents accidental double-buys. |
| **6.5 Fee Accounting** | Fee rate assumptions, fee asset (base vs. quote vs. exchange token), and how net position qty is calculated. | Model conservative **`10 bps` (`0.10%`) taker fee** per side in backtest. In live OMS, **always read actual `fee` object and filled net base qty from exchange fills/balances** rather than assuming fee-free base quantities. | On Spot buys, fees are often deducted in the *base* asset (BTC), meaning buying `0.1000` BTC yields `0.0999` BTC in wallet—failing to account for this causes sell orders to reject for `InsufficientFunds`. |
| **6.6 Rate Limiting & Retries** | How API rate limits and transient network/5xx errors are handled. | Enable CCXT `enableRateLimit: True`; retry **only idempotent read calls and pre-submission checks** with exponential backoff + jitter (max `3` retries: `1s, 2s, 4s`). Never auto-retry `create_order` blindly on ambiguous `RequestTimeout`—reconcile first. | Respects exchange bans while avoiding duplicate executions. |
| **6.7 Exchange Metadata Refresh** | When `load_markets()` (precision, limits, status) is refreshed. | Load at startup and refresh every **`24h`** (or on precision rejection). Cache in memory for the cycle. | Exchanges occasionally change `min_cost`, `tickSize`, or symbol status without notice. |
| **6.8 Startup & Periodic Reconciliation** | How discrepancies between local SQLite state and live exchange balances/orders are resolved. | Run **`reconcile()` on startup and before every bar-evaluation cycle**:<br>1. Fetch open orders & spot balances from exchange.<br>2. Reconcile any `SUBMITTING`/`OPEN`/`UNKNOWN` local orders against exchange order history.<br>3. If local position != exchange balance beyond dust tolerance (`> min_amount`), **halt automated entries**, log `RECONCILIATION_MISMATCH`, alert operator (configurable strict mode vs. adopt-exchange-balance mode; **default: HALT on mismatch**). | Silently overwriting or ignoring mismatched balances hides bugs or manual interference and leads to doubled exposure or failed exits. |

---

## 7. Backtesting, Simulation & Promotion Gates

| Item | What Must Be Specified | Default Choice | Reason |
| :--- | :--- | :--- | :--- |
| **7.1 Code Sharing Architecture** | Separate research notebook script vs. unified engine sharing production strategy & risk code. | **Single shared `Strategy` + `Risk` + `Portfolio` domain logic** driven by a `SimulatedExchangePort` in backtests and `CcxtExchangePort` in live/paper. | Eliminates "backtest-to-live drift" where the live bot implements a slightly different indicator, rounding rule, or stop condition than the backtest. |
| **7.2 Fill Price & Slippage Model** | How simulated fills are priced on historical OHLCV bars. | **Next-bar `open` (or `close` + realistic spread/slippage)** with explicit **`0.10%` fee + `0.05%` (`5 bps`) slippage** per side (`15 bps` total one-way, `30 bps` round-trip). **Conservative intrabar stop fill:** if bar `low <= stop_price`, fill at `min(open, stop_price) * (1 - slippage)`. | Prevents optimistic fantasy backtests that ignore bid-ask crossing and adverse stop gaps. |
| **7.3 Validation Methodology** | In-sample vs. out-of-sample split, walk-forward, parameter sensitivity. | **1. Train / OOS split:** e.g., 2020–2023 In-Sample, 2024–present Out-of-Sample.<br>**2. Walk-forward validation** across rolling windows.<br>**3. Parameter plateau check:** vary parameters ±20% (e.g., Donchian `16–24`, EMA `40–60`) to verify smooth performance plateau rather than sharp spiky overfitting. | Ensures robustness over curve-fitting. |
| **7.4 Minimum Data & Trade Significance** | Minimum backtest duration and trade count required to trust statistics. | **≥ 4 years of `4h` history** covering both bull and bear regimes, with **≥ 100 closed trades** across the portfolio. | Fewer than ~100 trades produces wide confidence intervals where luck masks negative expectancy. |
| **7.5 Promotion Gates (Backtest → Paper → Live)** | Quantitative criteria required before risking real money. | **Backtest → Paper Gate:** OOS Sharpe ≥ `1.0`, Profit Factor ≥ `1.3`, Max Drawdown ≤ `25%`, beats 50/50 B&H on Calmar.<br>**Paper → Micro-Live Gate:** Minimum **14–30 days** continuous shadow/paper operation with **0 unhandled exceptions**, **100% reconciliation accuracy**, and realized slippage within `2x` of model.<br>**Micro-Live → Full Capital Gate:** 30 days live at 10% target capital matching paper behavior. | Phased rollout catches API, rounding, and operational bugs when the financial stake is zero or tiny. |
| **7.6 Paper / Shadow Mode Definition** | How "paper trading" works (exchange testnet vs. live market data + local simulated OMS). | **Shadow Mode (Default):** Consume **real live Bybit mainnet market data**, execute orders against the **local `SimulatedExchangePort` + SQLite state** using real live order book bid/ask quotes for fill simulation. (Optionally also test connectivity on Bybit Testnet.) | Crypto exchange testnets frequently have broken, illiquid, or unrealistic order books and missing history; shadow mode tests real market conditions safely. |

---

## 8. Software Architecture, Tech Stack & Precision Rules

| Item | What Must Be Specified | Default Choice | Reason |
| :--- | :--- | :--- | :--- |
| **8.1 Python Version & Tooling** | Interpreter version, dependency/venv manager, packaging layout. | **Python `>=3.12`**, **`uv`** lockfile (`uv.lock`), **`src/bot/`** package layout with `hatchling` and `py.typed` (per `pyproject.toml`). | Modern typing syntax, fast deterministic builds via `uv`, clean import isolation via `src/` layout. |
| **8.2 Core Libraries** | Exchange API, validation, CLI, logging, data, HTTP. | **Exchange:** `ccxt`<br>**Models/Config:** `pydantic v2`<br>**Data:** `pandas` + `pyarrow`<br>**Logging:** `structlog`<br>**CLI:** `typer`<br>**Alerts/HTTP:** `httpx` | Matches every dependency already declared in `pyproject.toml`. |
| **8.3 Module / Layer Boundaries** | Package decomposition and dependency direction (clean/hexagonal architecture). | `bot.domain` (pure models, `Decimal` math, invariants—**zero I/O**)<br>`bot.strategy` (pure signal generation)<br>`bot.risk` (sizing, limits, circuit breakers)<br>`bot.execution` (OMS state machine, reconciliation)<br>`bot.data` (ingestion, validation, Parquet store)<br>`bot.adapters` (CCXT live adapter, simulated backtest/paper adapter, SQLite repo, notifier)<br>`bot.cli` (`typer` entrypoints). | Strict separation lets `domain`, `strategy`, `risk`, and `execution` be unit-tested in milliseconds without network or database mocks, and matches `pyproject.toml`'s strict `mypy` overrides (`bot.domain.*`, `bot.risk.*`, `bot.execution.*`). |
| **8.4 Numeric Precision Rules** | Where `Decimal` vs. `float` is used. | **`Decimal` (exact)** for all prices, quantities, balances, fees, PnL, and tick/lot quantization in `domain`, `risk`, `execution`, and `storage`. **`float64`** allowed *only* inside vectorized indicator math (`pandas` EMA/ATR/Donchian) before casting signal thresholds/outputs cleanly. | Binary `float` causes `0.1 + 0.2 != 0.3` bugs, balance reconciliation drift, and exchange precision rejections. |
| **8.5 Concurrency & Execution Loop** | Single-process synchronous loop, `asyncio`, or multi-process workers. | **Single-threaded synchronous loop** (wake on next `4h` bar close + `5s`, plus optional `60s` heartbeat / emergency stop check) protected by an **OS file lock (`fcntl`/`msvcrt` or PID lockfile)** to prevent dual instances. | For a 2-symbol `4h` spot bot, `asyncio` adds race conditions and debugging friction with zero performance benefit. A PID/file lock prevents catastrophic double-execution if cron/systemd accidentally spawns a second instance. |
| **8.6 CLI Interface** | Commands the operator uses to run and manage the bot. | `bot data sync` (backfill & validate OHLCV)<br>`bot backtest --config ...` (run simulation & report)<br>`bot run --mode shadow\|live` (start trading daemon)<br>`bot status` (positions, equity, open orders, health)<br>`bot reconcile` (audit/sync exchange vs. DB)<br>`bot flatten --confirm` (emergency cancel-all + sell-all). | Gives clean operational control without needing a web UI. |

---

## 9. Configuration, State Persistence & Crash Recovery

| Item | What Must Be Specified | Default Choice | Reason |
| :--- | :--- | :--- | :--- |
| **9.1 Config Format & Validation** | Where parameters live, schema validation, and environment separation. | **TOML or YAML config files** under `config/` (`base.toml`, `shadow.toml`, `live.toml`) parsed into **immutable frozen Pydantic v2 models** with strict `extra="forbid"` and bounds checks (e.g., `0 < risk_per_trade <= 0.05`). **No secrets in config files.** | Rejects typos and dangerous misconfigurations (e.g. `risk_per_trade = 50` instead of `0.50`) at startup before any trade happens. |
| **9.2 Config Versioning & Provenance** | Knowing exact parameters used for any historical trade or backtest run. | Compute **`config_hash` (SHA-256 of canonical JSON)** at startup and store it on every `run_id`, order, and backtest report. | Guarantees you can reproduce any run or explain why the bot made a decision weeks later. |
| **9.3 Persistence Engine** | Where orders, fills, positions, equity snapshots, and risk flags are stored. | **SQLite** with **`WAL` (Write-Ahead Logging)** mode enabled, `FOREIGN KEY` enforcement, and `BEGIN IMMEDIATE` transactions. | Zero external DB server to administer/fail, ACID compliant, fast for low-frequency trading, and trivial to back up as a single file. |
| **9.4 Database Schema Core Tables** | Minimum tables required for complete state and auditability. | 1. `runs` (`run_id`, `mode`, `started_at`, `config_hash`, `status`)<br>2. `orders` (`client_order_id` PK, `exchange_order_id`, `symbol`, `side`, `type`, `qty`, `limit_price`, `filled_qty`, `avg_fill_price`, `status`, `bar_ts`, timestamps)<br>3. `fills` (`fill_id` PK, `client_order_id` FK, `qty`, `price`, `fee_amount`, `fee_asset`, `ts`)<br>4. `positions` (`symbol` PK, `qty`, `avg_entry_price`, `stop_price`, `highest_close`, `opened_at`, `cooldown_until_ts`)<br>5. `equity_snapshots` (`ts`, `total_equity_usdt`, `cash_usdt`, `hwm_usdt`, `drawdown_pct`)<br>6. `system_flags` (`key`, `value`, e.g., `kill_switch_active`, `last_processed_bar_ts`). | Captures full lifecycle state, trailing stop state (`highest_close`, `stop_price`), cooldowns, and circuit-breaker flags across restarts. |
| **9.5 Crash Recovery & Idempotent Bar Processing** | What happens if the machine loses power mid-bar or mid-order. | 1. **Write-ahead intent:** Persist order row as `CREATED` in SQLite *before* calling `exchange.create_order`.<br>2. Track `last_processed_bar_ts` per symbol; on restart, reconcile pending orders first, then evaluate missed closed bar only if within freshness window (e.g., `< 15 min` past bar close for entries; exits always evaluated).<br>3. Never evaluate the same `(symbol, bar_ts)` twice for entries. | Prevents lost orders, duplicate entries after restarts, and stale breakout chasing hours after a crash. |

---

## 10. Testing, Verification & Chaos Drills

| Item | What Must Be Specified | Default Choice | Reason |
| :--- | :--- | :--- | :--- |
| **10.1 Static Analysis & Type Safety** | Linting, formatting, strict type-checking, dependency vulnerability scanning. | **`ruff check .`** (incl. `DTZ` UTC rules), **`ruff format --check .`**, **`mypy`** (strict on `bot.domain.*`, `bot.risk.*`, `bot.execution.*`), **`pip-audit`**, enforced via `Makefile` (`make check`) and `.pre-commit-config.yaml`. | Already configured in `pyproject.toml` and `Makefile`; catches naive datetimes, type mismatches, and vulnerable packages early. |
| **10.2 Unit & Property-Based Tests** | Coverage targets and invariant checks (`tests/unit/`). | **`pytest` + `hypothesis`**:<br>• **Domain/Risk/Execution coverage ≥ 90%**<br>• Property tests proving: quantized qty never exceeds balance or risk cap; `Decimal` conservation of cash + positions ± fees = equity; order state machine rejects illegal transitions; indicator parity against naive reference implementations. | Property-based testing (`hypothesis`) finds edge cases (dust quantities, tiny prices, extreme ATR=0) that hand-written examples miss. |
| **10.3 Integration Tests** | Testing adapters, SQLite persistence, and end-to-end backtest/shadow loops (`tests/integration/`). | **Offline replay tests** using recorded exchange market/order JSON fixtures + temporary SQLite DBs; separate **`@pytest.mark.network`** suite run manually against live Bybit read-only / testnet endpoints. | Matches `pyproject.toml`'s `-m 'not network'` pytest config; keeps CI fast and deterministic. |
| **10.4 Failure & Chaos Drills** | Explicit simulations of catastrophic production failures (`tests/drills/`). | Mandatory drill suite covering:<br>1. **Network timeout on `create_order`** (where order actually succeeded on exchange → reconcile catches it without double-buy)<br>2. **Partial fill leaving dust below `min_cost`**<br>3. **Exchange 429 rate-limit / 503 maintenance**<br>4. **Process crash after `CREATED` DB write before API call**<br>5. **Missing / stale OHLCV candle gap**<br>6. **Kill-switch trigger at `-15%` drawdown** (verifying flatten + halt persistence across restart). | `tests/drills/` already exists in the repo; trading bots rarely fail on happy paths—they fail on partial fills and network timeouts. |

---

## 11. Observability, Alerting & Audit Ledger

| Item | What Must Be Specified | Default Choice | Reason |
| :--- | :--- | :--- | :--- |
| **11.1 Structured Logging** | Log format, verbosity, rotation, secret redaction. | **`structlog`** outputting JSON lines to rotating files (`logs/bot.jsonl`, 14-day retention) + human-readable console output in dev; include `run_id`, `bar_ts`, `symbol`, `client_order_id`; **strictly redact API keys/secrets/signatures**. | Machine-parseable logs make post-mortem debugging trivial without leaking credentials. |
| **11.2 Telemetry & Health Checks** | How you know the bot is alive and healthy without SSHing in. | **Periodic heartbeat log + alert/dead-man's-switch** every `4h` bar close (summary: equity, drawdown, open positions, API error count, last bar timestamp). Optional local `/health` or heartbeat webhook ping (e.g., Healthchecks.io via `httpx`). | Silent failures (bot crashed or hung) are as dangerous as active bugs when stops are software-managed. |
| **11.3 Real-Time Alerting** | Channels and severity levels for notifications. | **Telegram Bot API or Discord Webhook** via `httpx`:<br>• **INFO:** Order filled, position opened/closed, daily summary<br>• **WARNING:** Data gap, spread guard skip, API retry<br>• **CRITICAL:** Reconciliation mismatch, circuit breaker tripped, unhandled crash, missed heartbeat. | Zero-setup mobile push alerts for events that require awareness or immediate intervention. |
| **11.4 Performance & Execution Analytics** | Tracking actual vs. expected execution quality. | Log **expected signal price (`bar_close` / `mid`) vs. actual `avg_fill_price`** (`implementation_shortfall_bps`) and actual fee per trade. | Alerts you early if live slippage significantly exceeds backtest assumptions (`5 bps`). |
| **11.5 Audit & Tax Export** | Reconstructing every balance change for accounting/taxes. | Deterministic CLI export (`bot export-ledger --format csv`) joining `orders`, `fills`, and `equity_snapshots` with UTC timestamps, cost basis, realized PnL, and fees. | Essential for tax reporting (FIFO/specific-ID) and financial auditing. |

---

## 12. Security, Infrastructure & Operations

| Item | What Must Be Specified | Default Choice | Reason |
| :--- | :--- | :--- | :--- |
| **12.1 API Key Security & Least Privilege** | Key permissions, storage, and network restrictions. | **1. Spot Trade + Read ONLY** (Withdrawals & Transfers **strictly disabled**)<br>**2. IP Whitelist** bound to production server static IP<br>**3. Secrets stored in `.env` (`chmod 600`, gitignored) or OS/cloud secret manager**—never hardcoded or committed. | Even if the host or keys are compromised, attackers cannot withdraw funds; IP whitelisting blocks unauthorized API usage. |
| **12.2 Hosting & Compute Environment** | Local laptop vs. dedicated VPS; region and uptime SLA. | **Dedicated Linux VPS (e.g., 1–2 vCPU, 1–2 GB RAM)** in a region with low latency and legal access to Bybit (e.g., EU/Singapore as permitted—not a personal laptop that sleeps). | Laptops sleep, drop Wi-Fi, and reboot for OS updates, missing bar closes and trailing stops. |
| **12.3 Process Supervision & Clock Sync** | Auto-restart on crash and time synchronization. | **`systemd` service** (`Restart=on-failure`, `RestartSec=10`) + **`chrony` / `systemd-timesyncd` NTP** keeping clock drift `< 500ms`. | Bybit/CCXT signed requests fail on clock drift (`recvWindow` errors) and `systemd` guarantees automatic recovery from transient OS/process issues. |
| **12.4 Backups & Disaster Recovery** | Backing up state and recovering from host loss. | Automated **daily encrypted backup of SQLite DB** (`sqlite3 .backup` safe hot-copy) + config/logs to off-host object storage, retaining 30 days. | Protects trade ledger, trailing stop state, and tax history if the VPS disk fails. |
| **12.5 Emergency Runbooks** | Written step-by-step procedures for incidents. | Documented runbooks in `docs/RUNBOOKS.md` for:<br>1. **Emergency Kill & Flatten** (`bot flatten --confirm`, then disable API key in exchange UI)<br>2. **Reconciliation Mismatch Recovery**<br>3. **API Key Rotation**<br>4. **Clean Upgrade / Config Change** (deploy only between bar closes, never mid-order). | During a live market crash, operators should follow a tested checklist, not improvise. |
| **12.6 Regulatory, Jurisdiction & Exchange ToS** | Legal eligibility and compliance checks. | Verify **Bybit Spot availability and KYC rules in operator's jurisdiction** before funding; comply with API rate-limit and wash-trading policies (single subaccount, no self-trading). | Using restricted venues via VPN risks account freezes and locked funds. |

---

## 13. Pre-Build Sign-Off Checklist

Before writing domain or execution code, confirm every critical lock below (mark `[x]` once finalized):

- [ ] **Market & Venue:** Bybit Spot, dedicated subaccount, `USDT` quote, `["BTC/USDT", "ETH/USDT"]` confirmed.
- [ ] **Strategy Math:** `4h` UTC closed-bar evaluation; 20-bar Donchian entry + `EMA(50) > EMA(200)` filter; 10-bar Donchian exit; `250`-bar warmup; `3`-bar stop cooldown.
- [ ] **Risk & Stops:** `1.0%` equity risk per trade via `2.5 * ATR(14)` stop; `3.0 * ATR(14)` Chandelier trailing stop; `50%` max single position; `5%` min cash buffer; `-3%` daily loss pause; `-15%` max drawdown kill-switch.
- [ ] **Execution & OMS:** Marketable limit (`±20 bps` collar), `15s` TTL, deterministic `clientOrderId`, reconcile-before-retry, `FLOOR` precision rounding, explicit `DUST` handling, actual net-of-fee balance accounting.
- [ ] **Data & Backtest Parity:** Shared `Strategy`/`Risk`/`Portfolio` code across backtest, shadow, and live; `15 bps` total one-way cost assumption (`10 bps` fee + `5 bps` slippage); OOS + parameter plateau + 14-day shadow gate passed before live funds.
- [ ] **Architecture & Ops:** Python 3.12+ (`uv`), `Decimal` in domain/OMS, SQLite WAL state + PID lock, `structlog` JSON + Telegram/Discord alerts, API keys Spot-only + IP-whitelisted on supervised Linux VPS with NTP.
