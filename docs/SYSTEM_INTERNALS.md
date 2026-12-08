# System Architecture & Engineering Internals

> High-density technical guide to how **TradingBot** actually works in code (`src/bot/`), how specifications map onto implementation, where deliberate heuristics or gaps exist, and how to modify the system safely.

---

## 1. System Overview & Core Mental Model

TradingBot is a **single-threaded, synchronous, closed-bar state machine** running on a `4h` UTC cadence (`00:00`, `04:00`, `08:00`, `12:00`, `16:00`, `20:00 UTC`). Rather than running streaming WebSockets or an async event bus, it wakes after each closed bar (`bar_close + 5s`), pulls immutable snapshots, runs pure deterministic domain logic, persists write-ahead intents to SQLite, and converges toward terminal order/portfolio state.

### Architectural Layering (Strict Dependency Direction)

```text
  cli.py / runner.py (TradingDaemon) / backtest/simulator.py
         │                        │
         ▼                        ▼
   execution/ (OMS,          alerts/ & adapters/
   reconcile, flatten)       (CCXT, Binance Vision, Shadow, SQLite WAL)
         │
         ▼
   risk/ (RiskManager) ──▶ strategy/ (MarketView, TrendFollowing)
         │                        │
         └──────────┬─────────────┘
                    ▼
        domain/ (Decimal math, Order FSM, PortfolioState)  <-- zero I/O
```

- **Pure Core (`domain`, `strategy`, `risk`, `execution`):** Zero filesystem, clock, or network imports (`now_utc` / `bar_ts` injected everywhere). Strict `mypy` overrides (`disallow_untyped_defs`, `disallow_any_generics`, `warn_return_any`) guard `bot.domain.*`, `bot.risk.*`, and `bot.execution.*`.
- **Single Shared Alpha/Risk Path:** `BacktestSimulator` and `TradingDaemon` both execute `TrendFollowingStrategy.evaluate()` and `RiskManager` sizing/stop logic against `PortfolioState`. Only the outer harness changes (`BacktestSimulator` simulates fills in-memory; `TradingDaemon` delegates through `ExecutionEngine` -> `ExchangePort`).
- **Dual Representation:** Finite `Decimal` for all money, prices, quantities, fees, and filter checks; `float64` strictly inside `pandas` vectorized indicators and post-hoc performance statistics.

---

## 2. Mapping of Specs → Technical Reality

### 2.1 Market Data, UTC Discipline & Missing Bars

- **Spec Requirement:** Fetch `4h` candles, store validated Parquet, never use naive datetimes, never forward-fill missing live bars, and protect against stablecoin depegs.
- **Technical Realization:**
  - `latest_expected_closed_bar_open()` converts `now_utc` via integer floor division:
    ```python
    latest_ready_close_epoch = int(now.timestamp()) - grace_seconds
    open_epoch = ((latest_ready_close_epoch // tf_sec) - 1) * tf_sec
    ```
  - `ParquetCandleStore` maintains append-only raw (`data/raw/<exchange>/`) and deduplicated Snappy-compressed Arrow tables (`OHLCV_ARROW_SCHEMA`) in `data/curated/<exchange>/` via atomic `tmp` + `os.replace`.
  - Live/Shadow `process_bar()` runs `filter_closed_candles()` (`ts + 4h + 5s <= now_utc`) -> `validate_ohlcv_frame(allow_gaps=False)`.
  - If `latest_ts != utc_bar` or validation fails, symbol enters `entry_blocked_symbols`. `_warn_gap_once` sends at most **1 warning alert per `(symbol, bar_ts)`**. Up to `entry_freshness_minutes` (`15m`), `run()` keeps `_has_unprocessed_symbol()` true to retry fetching on the next wakeup; past `15m`, `_exhausted_gap_bars` suppresses further retries.
- **Tech Stack Used:** `ccxt` (`enableRateLimit=True`), `httpx` (Binance Vision), `pandas` + `pyarrow`, Ruff `DTZ` lint rule, `ensure_utc()`.
- **Gaps, Deviations & Heuristics:**
  - **Bybit DNS Blocker Workaround (`BinanceVisionDataAdapter`):** Because `api.bybit.com` fails DNS resolution on the local dev host, `BinanceVisionDataAdapter` queries keyless `https://data-api.binance.vision` (`/api/v3/klines`, `/api/v3/depth`, `/api/v3/ticker/bookTicker`). Because it raises `NotImplementedError` on `load_markets()`, `--mode shadow --source binance` injects static `default_bybit_spot_rules()` into `ShadowExchangePort`.
  - **Binance Microsecond Heuristic:** `_parse_binance_ts` converts timestamps `> 1e14` as microseconds and smaller values as milliseconds (Binance Vision started returning 16-digit us timestamps on historical ranges in 2025+).
  - **Synthetic Wall-Clock Snapshot Timestamps:** `BinanceVisionDataAdapter.fetch_order_book()` and `fetch_ticker()` stamp `datetime.now(UTC)` locally rather than reading server event time.
  - **Stablecoin Depeg Check Scope:** `_check_stablecoin_peg()` uses `getattr(self._exchange, "check_stablecoin_depeg", None)` which only exists on `CcxtExchangePort` (checking `USDC/USDT` deviation `> 2%`). In Shadow and Backtest modes, it silently returns `True`.

---

### 2.2 Strategy Engine & Anti-Lookahead

- **Spec Requirement:** `4h` closed-bar evaluation, `250`-bar warmup, `close > DonchianUpper(20)` AND `EMA(50) > EMA(200)`, `10`-bar Donchian exit or Chandelier trailing stop, `(close - EMA50)/ATR14` priority, `3`-bar stop cooldown, zero pyramiding.
- **Technical Realization:**
  - `MarketView.from_dataframe()` filters rows strictly `timestamp <= decision_bar_ts` and rejects non-monotonic or duplicate timestamps.
  - `donchian_upper` and `donchian_lower` explicitly call `.shift(1).rolling(window=...).max()/min()` so current bar `high[t]` never compares against itself.
  - `atr()` manually computes Wilder's RMA (`alpha = 1 / period`, SMA-seeded over first `period` True Ranges) rather than relying on ambiguous pandas `ewm` conventions.
  - `TrendFollowingStrategy.evaluate()` sorts universe symbols deterministically, evaluates exits **before** entries, skips entries during cooldown (`utc_bar_ts < cooldown_until`), and ranks entries by `(-priority_score, symbol)`.
- **Performance Optimization (`MarketView.for_snapshot`):** Calling `df[ts <= t]` + pandas indicators inside a 15,000-bar backtest loop is $O(N^2)$. `BacktestSimulator.run()` bypasses this via `_precompute_snapshots(df, config)` once up front ($O(N)$), passing lightweight `IndicatorSnapshot` dicts and `MarketView.for_snapshot()` stubs into `strategy.evaluate()`. `TradingDaemon` calls full `MarketView.from_dataframe()` live.
- **Deviations:** `indicators.py` uses `float64` internally and casts via `Decimal(str(val))` at `IndicatorSnapshot` construction, so sub-ULP binary float artifacts (`str(...)`) propagate into `atr14` and `priority_score`, though final quantities/prices always quantize down via `Decimal`.

---

### 2.3 Risk Sizing, Quantization & Circuit Breakers

- **Spec Requirement:** `1%` equity risk across `2.5 * ATR(14)` stop; `3.0 * ATR(14)` monotonic Chandelier stop; `50%` single-position cap; `95%` max deployed / `5%` cash buffer; `FLOOR` quantization; explicit `DUST`; spread/deviation guards; `-3%` daily loss pause; `-15%` max drawdown kill-switch.
- **Technical Realization (`RiskManager` + `PortfolioState`):**
  - `size_entry()` computes `equity = cash + reserved + sum(pos.qty * mark)`, `raw_qty = (equity * 0.01) / (2.5 * atr14)`, clamps notional against `min(0.50*eq, 0.95*eq - deployed - reserved_additional, free_cash - reserved_additional - 0.05*eq)`, floors quantity (`floor_to_step`) to `step_size`, and verifies `notional >= min_cost * 1.05`.
  - `PortfolioState.apply_fill()` enforces exact Spot wallet mechanics:
    - **BUY (`fee_asset == BASE`):** reduces cash by `qty * price`, credits `qty - fee_amount` base. If `net_base < min_amount` or `< min_cost`, stores in `DustBalance` instead of `Position`.
    - **SELL:** debits base `qty`, adds `(qty * price) - fee_quote`, accumulates `realized_pnl_usdt` against fractional cost basis (`pos.total_cost_quote * (qty / pos.qty)`), and moves any unsellable remainder into `DustBalance` while removing `Position` (`position closed`).
- **Gaps, Deviations & Heuristics:**
  - **Symmetrical Price Flooring (`quantize_price`):** Contrary to typical side-specific rounding, `quantize_price(price, rules, side)` ignores `side` and calls `floor_to_step(price, rules.tick_size)` for both BUY and SELL (`ExecutionEngine` adds `max(rules.tick_size, ...)` to prevent 0).
  - **No `reserved_additional` Subtracted for Exit Commissions / Re-Entry Timing:** `RiskManager.size_entry` accepts `reserved_additional_usdt` only across multiple `ENTER` signals within a single `evaluate()` loop; cash freed by `EXIT` signals in the same bar is immediately usable only in `BacktestSimulator` (if `fill_on="close"`) or live when `EXIT` actually finishes synchronously before `ENTER` runs.
  - **Stop-Cooldown Trigger Scope:** Cooldown (`3` bars) is set on `TRAILING_STOP` (and `INTRABAR_STOP` in backtest), **not** on `DONCHIAN_EXIT`, and **not** when an exchange-resident `STOP_LIMIT` fills offline and is later discovered by `reconcile_state()` (because `reconcile_state()` passes `stop_exit_cooldown_until=None`).

---

### 2.4 Execution Engine (OMS), Stops & Reconciliation

- **Spec Requirement:** Idempotent `clientOrderId`, explicit order state machine, write-ahead SQLite persistence, `±20 bps` marketable limit collar, `15s` TTL polling, `2x` risk exchange hard stop (`live.toml`), startup/pre-bar reconciliation.
- **Technical Realization:**
  - `make_client_order_id()` generates `tb-{bt|sh|lv}-{BASEQUOTE}-{epoch}-{b|s}-{seq:02d}` (`<= 36` chars for Bybit `orderLinkId`).
  - `ExecutionEngine.execute_proposal()` writes `CREATED` -> `SUBMITTING` in SQLite *before* invoking `exchange.create_order()`.
  - `ccxt.RequestTimeout` / transient failure transitions the order to `UNKNOWN_NEEDS_RECONCILE`, immediately queries `fetch_order_by_client_id()`, and if not found sets persistent `reconciliation_halted = "true"` instead of retrying `create_order()`.
  - Open orders poll every `2s` up to `15s` (`max_polls = ttl // poll_interval`), then call `cancel_order()`.
  - In `CcxtExchangePort`:
    - `fetch_order_by_client_id()` skips CCXT's `fetch_order` (which throws `ArgumentsRequired` when `id=""`) and queries `fetch_open_orders` then `fetch_closed_orders` with `{"orderLinkId": client_order_id}`.
    - `cancel_order()` handles empty Bybit `/v5/order/cancel` payloads by immediately falling back to `fetch_order_by_client_id()` to recover terminal status and partial fills.
- **Gaps, Deviations & Heuristics:**
  - **Multi-Layered Stop Architecture (Divergence Between Modes):**
    - `BacktestSimulator`: Exits intrabar at `min(open, pos.stop_price) * (1 - slip)` whenever `bar.low <= pos.stop_price`.
    - `TradingDaemon`: Exits at bar close (`close <= pos.stop_price` or `< donchian_exit_low`), **plus** runs `check_intrabar_emergency()` between bars with an extra **50% stop-distance buffer** (`emergency_floor = stop_price - 0.5 * max(entry - stop_price, stop_price * 0.02)`, `seq=98`, `bar_ts=utc_now`), **plus** places an optional resting exchange `STOP_LIMIT` order (`orderFilter="StopOrder"`) at `entry - 2.0 * (entry - initial_stop)` with `-1.0%` limit collar (`seq=90`).
  - **Shadow Mode `STOP_LIMIT` Is Static:** If `enable_exchange_hard_stop = true` under `ShadowExchangePort`, it locks base funds and marks `STOP_LIMIT` `OPEN`, **but never simulates triggering/filling it** on subsequent price drops—only cancels it cleanly when a bar-close exit runs.
  - **Empty `fills` Recovery:** `_map_ccxt_order` inspects `raw["trades"]`; when a CCXT exchange returns `filled > 0` without inline `trades`, both `ExecutionEngine._apply_exchange_result` and `reconcile_state()` explicitly call `fetch_fills_for_order()` (`fetch_my_trades(..., limit=50)`). **Assumption/Risk:** if >50 trades exist on the symbol since that order filled, `fetch_my_trades(limit=50)` could miss older partial fills!
  - **Order Reserved Cash Release Approximation on Partial Reconcile (`reconcile.py:96-102`):** Releases `min(reserved_usdt, (qty - filled_qty) * limit_price)` when a reconciled BUY transitions terminal, which cleanly handles average price improvement vs limit price.
  - **`quote_tolerance_usdt = Decimal("1.0")`:** `reconcile_state()` allows `$1.00` USDT drift before flagging `QUOTE_BALANCE_MISMATCH` to avoid false halts from dust rounding or fee-tier rebates.

---

### 2.5 Persistence, Configuration & Crash Recovery

- **Spec Requirement:** Strict immutable validated config, hashed provenance, WAL SQLite state, crash-safe idempotency, PID locking.
- **Technical Realization:**
  - `load_config()` merges `config/base.toml` (auto-resolved upward relative to the selected config directory or project root) with the mode TOML using Pydantic v2 `ConfigDict(frozen=True, extra="forbid")`, computing canonical SHA-256 `config_hash()`.
  - `SqliteStateRepository` enforces `journal_mode=WAL`, `synchronous=NORMAL`, `foreign_keys=ON`, `busy_timeout=5000`, and manual `BEGIN IMMEDIATE` context management (`isolation_level=None`). Versioned DDL in `migrations.py` (`001` base tables + `002` `orders.stop_price`).
  - `save_portfolio_state()` atomically rewrites `positions`, `dust_balances`, `cooldowns`, and appends an `equity_snapshots` row inside one `BEGIN IMMEDIATE` transaction.
- **Dev Tooling Deviation:** On Windows (`Python 3.14` + `uv`), `.venv/Scripts/pytest.exe` and `mypy.exe` fail trampoline path canonicalization, so `Makefile` and developer commands invoke `uv run python -m pytest` / `uv run python -m mypy`. `InstanceLock` uses conditional imports (`msvcrt.locking` on `win32`, `fcntl.flock` on POSIX).

---

## 3. Key Implementation Decisions & Trade-offs (80/20)

| Decision | Alternative Not Taken | Why Chosen & Practical Trade-off |
| :--- | :--- | :--- |
| **Precomputed `IndicatorSnapshot` fast-path in Backtest** | Re-slicing full `DataFrame` on all 15,184 bars (`MarketView.from_dataframe`) | Turns 6-year backtest + 27-point parameter sweep from minutes into seconds. **Trade-off:** Simulator relies on precomputation parity with `MarketView.from_dataframe`; unit tests cross-verify identical snapshots. |
| **Dual `BinanceVisionDataAdapter` + `ShadowExchangePort`** | Requiring Bybit connectivity or Bybit Testnet | Bybit public API is DNS-blocked on some networks, and Testnet order books are broken/thin. **Trade-off:** Shadow `--source binance` falls back to static `default_bybit_spot_rules()` and assumes Binance Spot price/spread approximates Bybit Spot. |
| **Strict HALT on reconciliation mismatch (`reconciliation_halted`)** | Auto-adopting exchange balances into local state | Prevents silent doubled positions or masking unauthorized subaccount activity. **Trade-off:** Requires manual operator SQLite intervention (`docs/RUNBOOKS.md`) to un-halt after drift. |
| **Write-ahead `CREATED` order row + deterministic `cid`** | Generating UUID `cid` per attempt or writing DB after HTTP response | Makes timeouts idempotent (`execute_proposal` sees existing `cid` and returns immediately without double-buying). **Trade-off:** Re-trying an aborted intent on the exact same bar requires incrementing `seq`. |
| **Snapshot Portfolio Persistence (DELETE + INSERT tables in 1 tx)** | Event-sourcing portfolio state strictly from `fills` replay | Keeps startup instant and schema trivial (`positions`, `dust_balances`, `cooldowns`), while `orders`/`fills`/`equity_snapshots` remain append-only audit tables. |
| **Conservative `quote_tolerance_usdt = 1.0` & base tolerance `<= min_amount`** | Zero-tolerance exact equality | Avoids false-positive weekend halts caused by Bybit sub-satoshi fee rebates or dust rounding. |

---

## 4. Critical Flows / Execution Paths

### Path A: Normal Daemon Loop & `4h` Bar Processing (`runner.py`)
1. **`startup()`:** Acquire `InstanceLock` (`runs/*.lock`) -> insert `runs` row -> load `PortfolioState` (or initialize `10,000` USDT) -> if `ShadowExchangePort`, call `sync_from_state()` to rehydrate active orders & locked balances -> `load_markets(force=True)` -> run startup `reconcile_state()` -> emit `CRITICAL` if mismatched or `kill_switch_active`.
2. **Polling Loop (`run()`):** Compute `latest_bar = latest_expected_closed_bar_open(now)`. If any symbol lacks `last_processed_bar_ts:<SYM> == latest_bar` (and isn't in `_exhausted_gap_bars`), call `process_bar(latest_bar)`; else run `check_intrabar_emergency()` and `ping_heartbeat()`, then sleep `min(60s, seconds_to_next_bar_plus_5s)`.
3. **`process_bar(utc_bar)`:**
   - Abort early if `_is_halted()` (`kill_switch_active` or `reconciliation_halted`).
   - Run pre-cycle `reconcile_state()` (every cycle before evaluating signals!).
   - Fetch `warmup_bars + 20` (`270`) closed bars per symbol -> `validate_ohlcv_frame(allow_gaps=False)`. Missing/invalid symbols enter `entry_blocked_symbols`.
   - Mark equity & evaluate circuit breakers (`daily_loss_limit`, `max_drawdown`, `consecutive_rejections`). If `-15%` kill-switch trips -> execute `flatten_all()` immediately and return halted.
   - Check `_check_stablecoin_peg()` & `entry_freshness_minutes` (`<= 15m` since close).
   - Call `TrendFollowingStrategy.evaluate()`:
     - For `EXIT`: cancel any protective `STOP_LIMIT`, fetch `OrderBook`, size exit -> `execute_proposal()` (with `3`-bar cooldown if `TRAILING_STOP`).
     - For `ENTER` (skip if data gap, halted, stale bar, or already processed): fetch `OrderBook`, check spread (`<= 30 bps`) & deviation (`<= 1.5%`), reserve cash, `execute_proposal()`, optionally `place_protective_stop()`.
   - Advance Chandelier trailing stops monotonically for surviving positions; mark `last_processed_bar_ts:<SYM>`; persist `PortfolioState` + `equity_snapshots`; notify `INFO` + heartbeat.

### Path B: Idempotent OMS Order Execution (`oms.py`)
```text
Proposal ─▶ cid=tb-<mode>-<sym>-<bar>-<side>-<seq>
              ├─ cid in SQLite orders? ─▶ YES: return existing ExecutionOutcome (no API call)
              └─ NO ─▶ reserve BUY cash ─▶ write CREATED ─▶ write SUBMITTING
                         │
                         ▼  exchange.create_order()
           ┌─────────────┼──────────────────────┐
           ▼             ▼                      ▼
     RejectedError   Timeout/Transient       Success
     -> REJECTED     -> UNKNOWN_NEEDS_REC    -> apply fills + poll every 2s up to 15s
     -> release cash -> query by cid            ├─ FILLED -> release unspent reserve
     -> rej_count++  -> missing => HALT         └─ still open @ TTL -> cancel_order()
                                                                    -> refetch on empty cancel
```

### Path C: Kill-Switch & Emergency Flatten (`flatten.py`)
`bot flatten --confirm` or `-15%` drawdown sets `kill_switch_active = "true"` FIRST in SQLite -> cancels protective `STOP_LIMIT` orders -> cancels all `fetch_open_orders()` -> quantizes each surviving `Position` (skipping below `min_amount`/`min_cost`) -> submits emergency `SELL` orders (`±50 bps` collar, `seq=99`, `bar_ts=utc_now`) -> saves `PortfolioState`.

---

## 5. Important Non-Obvious Details, Invariants & Gotchas

1. **Always Persist Before Sending (`CREATED` -> `SUBMITTING`):** Even an OS `SIGKILL` mid-order leaves an active `SUBMITTING` row in SQLite; `reconcile_state()` resolves it on restart instead of silently orphaning an exchange position or double-buying.
2. **Write-Ahead Cash Reservation Can Trigger Unreachable Collar Reserve:** `size_entry` computes `allowed_notional` using `best_ask`, while `execute_proposal` reserves `qty * best_ask * (1 + 20 bps)`. If `free_cash` is right at the boundary, `oms.py:259` clamps `limit_price` down to `proposal.reference_price`; if still short (only possible on external state changes), it locally marks the order `REJECTED`.
3. **Spot Buy Fee Asset Trap:** Bybit Spot deducts buy commissions from the **received base asset** (e.g., buying `0.1000 BTC` nets `0.0999 BTC`). `PortfolioState._apply_buy_fill` deducts base fees cleanly so exits never attempt to sell unowned fractional BTC (`InsufficientFunds`).
4. **Intrabar Stop Gap Between Backtest and Live:** Because `TradingDaemon` checks software stops on bar closes (`4h`), uses an extra 50% buffer for intrabar polling emergencies, and sets exchange hard stops at `2x` initial risk, live drawdowns on sudden intrabar flash wicks that recover before bar close behave slightly differently than `BacktestSimulator` (which stops immediately on any `low <= stop_price`).
5. **`ShadowExchangePort.fetch_ohlcv` vs Closed-Bar Parity (`bot parity-check`):** `audit_shadow_parity()` forces `fill_on="close"` on `BacktestSimulator` (not `next_open`) and includes `BacktestResult.open_entry_timestamps` so positions still open at `window_end` are not falsely reported as `extra_in_shadow`, while filtering out `OrderType.STOP_LIMIT`.
6. **File-Handler Locking on Windows:** `configure_logging()` attaches a `TimedRotatingFileHandler` onto Python's root logger. Tests or short-lived callers on Windows creating temporary log directories must close/clear root logger handlers in `finally` before deleting `tmp_path` directories.
7. **2024–2026 Empirical OOS Note:** On real 2020–2026 Binance `4h` history (`runs/validation_2020_2026/validation.md`), full-sample (`272` trades) passes all promotion gates (`Sharpe 1.24`, `PF 1.71`, `MaxDD 14.86%`, Calmar `1.12` vs `0.44` B&H). In the isolated `2024+` OOS split (`110` trades), `Sharpe` is `0.96` (`< 1.0` threshold due to sideways 2025-H2–2026 windows), even though `PF = 1.50` and `MaxDD = 14.86%` pass cleanly.

---

## 6. Extension & Modification Guidance

- **Adding a Universe Pair (e.g., `SOL/USDT`):**
  1. Add `"SOL/USDT"` to `exchange.universe` in [config/base.toml](../config/base.toml).
  2. Add fallback rules in `default_bybit_spot_rules()` ([simulator.py](../src/bot/backtest/simulator.py)) if running offline backtests or `--source binance` shadow mode without live Bybit `load_markets()`.
  3. Decide whether `risk.max_concurrent_positions` (`2`) stays capped (relying on momentum priority `(close - EMA50)/ATR14`) or increases alongside rebalancing `max_position_notional_pct`.
- **Adding a New Exchange Adapter:** Implement `MarketDataPort` (`bot.data.ports`) and `ExchangePort` (`bot.execution.ports`). Ensure:
  - `fetch_order_by_client_id()` supports id lookup without relying on empty exchange IDs.
  - `create_order()` propagates explicit `ExchangeRejectedError` (non-retryable) vs `ExchangeTimeoutError` (ambiguous—triggers `UNKNOWN_NEEDS_RECONCILE`, NEVER retry!).
  - `cancel_order()` returns final `filled_qty` and `status` (refetching if exchange cancel ack omits them).
- **Changing Strategy Parameters or Rules:** Any edit to `StrategyConfig` defaults changes `BotConfig.config_hash()` (`SHA-256`). Keep indicators causal inside `bot.strategy.indicators` (`.shift(1)` for current-bar channels) and keep `_precompute_snapshots()` in `BacktestSimulator` synchronized with `TrendFollowingStrategy.compute_indicators()`.
- **Modifying SQLite Schema:** Never mutate `_MIGRATION_001_SQL` or `_MIGRATION_002_SQL`. Append a new `(3, _MIGRATION_003_SQL)` entry to `MIGRATIONS` in [migrations.py](../src/bot/storage/migrations.py) and update row serialization in [sqlite_repo.py](../src/bot/storage/sqlite_repo.py).
- **Resetting Persistent Operational Halts:** Never delete or mutate `kill_switch_active` / `reconciliation_halted` flags in code paths automatically; follow [RUNBOOKS.md](RUNBOOKS.md) after confirming `bot reconcile` reports `RECONCILE CLEAN`.
