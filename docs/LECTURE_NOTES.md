# TradingBot Engineering Lecture Notes: From Concept to Code

> **Who this is for:** An engineer or learner who wants to deeply understand **how and why** this trading system works—not just what files exist, but the financial problems, distributed-systems failure modes, mathematical trade-offs, and exact code implementations that make it reliable.

---

## Lecture 1: The Big Picture — What Problem Are We Solving?

### 1.1 Why Systematic Trend-Following on Crypto Spot?
Crypto markets alternate between violent upside expansions (`+100%` to `+400%` runs) and brutal multi-quarter drawdowns (`-70%` to `-85%`). A pure buy-and-hold portfolio (`50% BTC / 50% ETH`) captures upside but suffers catastrophic drawdowns (for instance, `79.59%` max drawdown over `2020–2026`).

This system implements a **long-only Spot trend-following** strategy on `BTC/USDT` and `ETH/USDT`. The thesis is simple:
1. When macro momentum and intermediate trend agree, participate with volatility-normalized risk.
2. When trend breaks or stops tighten, exit back into `USDT` cash and **sit out bear markets**.
3. Use **`1x` Spot** exclusively—no leverage, no funding-rate bleed, and zero liquidation price.

### 1.2 Why `4h` Closed Candles Instead of High-Frequency Trading?
Choosing the `4h` timeframe (`00:00`, `04:00`, `08:00`, `12:00`, `16:00`, `20:00 UTC`) completely changes the software engineering problem:
- **No millisecond race conditions:** A trade happens at most every 4 hours. Python REST requests taking `150ms` have virtually zero market impact or latency disadvantage.
- **Stateless REST over fragile WebSockets:** Maintaining 24/7 WebSocket streams introduces reconnect storms, dropped sequence numbers, and stale local order-book caches. Polling REST once per closed bar (plus lightweight heartbeat checks) is dramatically easier to reason about and recover from crashes.
- **No `asyncio` concurrency bugs:** Everything in `TradingDaemon` (`src/bot/runtime/runner.py`) runs in a **single-threaded synchronous loop**, protected against accidental duplicate launches by an OS file lock (`InstanceLock`).

### 1.3 How Hexagonal Architecture Eliminates Backtest-to-Live Drift
A classic failure in algorithmic trading is having *two implementations*: a research script (`pandas` notebook) and a separate live bot. Subtle differences (an unshifted Donchian window, slightly different ATR smoothing, forgetting fee rounding) silently ruin live performance.

To prevent this, `src/bot/` uses **Hexagonal (Ports & Adapters) Architecture**:

```text
  Driving Harnesses:   BacktestSimulator  |  TradingDaemon (Shadow / Live)
                             │            |             │
                             ▼            |             ▼
  Shared Pure Core:    TrendFollowingStrategy  ──▶  RiskManager  ──▶  PortfolioState
                             ▲                                               │
  Ports (Interfaces):  MarketDataPort                                  ExecutionEngine ──▶ ExchangePort
                             │                                                                   │
  Adapters:        BinanceVisionDataAdapter / CcxtMarketDataAdapter                ShadowExchangePort / CcxtExchangePort
```

The strategy (`bot.strategy`), risk math (`bot.risk`), and portfolio/order ledger (`bot.domain`, `bot.execution`) are **pure Python with zero network, clock, or filesystem calls**. They always accept timestamps (`now_utc`, `bar_ts`) as explicit parameters.
- In **`backtest` mode**, `BacktestSimulator` feeds historical Parquet frames into `TrendFollowingStrategy` and `RiskManager`, simulating fills locally.
- In **`shadow` mode**, `TradingDaemon` runs live against real market feeds, routing orders to `ShadowExchangePort` (an in-memory wallet using live top-of-book spreads).
- In **`live` mode**, the exact same `TradingDaemon` routes orders to `CcxtExchangePort` (real Bybit Spot API).

Notice also how `pyproject.toml` protects this core: `mypy` enforces strict type rules (`disallow_untyped_defs`, `disallow_any_generics`, `warn_return_any`) specifically on `bot.domain.*`, `bot.risk.*`, and `bot.execution.*`.

---

## Lecture 2: Time, Data Integrity & Avoiding Lookahead Bias

### 2.1 The Two Deadliest Bugs in Quantitative Research
If you walk away with one lesson from quantitative engineering, make it these two bugs:
1. **Timezone / Bar-Boundary Confusion:** Mixing local server time, DST shifts, or candle open vs. close timestamps causes strategies to trade on half-formed candles or miss bars at midnight.
2. **Lookahead Bias (Repainting):** Accidentally letting a calculation at timestamp $t$ touch data from $t + \Delta t$ (e.g., normalizing across an entire dataset or failing to shift a rolling high).

### 2.2 How TradingBot Solves Time: UTC + Open Time + Grace Delay
- **UTC Everywhere:** Every domain object passes timestamps through `ensure_utc()` (`src/bot/domain/models.py`). Passing a naive Python `datetime` throws `InvalidDomainValueError`. Even statically, `pyproject.toml` activates Ruff's `DTZ` rules so `datetime.now()` without `UTC` fails linting.
- **Open-Timestamp Convention:** Following CCXT/exchange standards, a candle timestamp `t` (say `2026-12-06T08:00:00Z`) represents the **interval open** `[08:00, 12:00)`. That candle does **not** finish trading until `12:00:00Z`.
- **The 5-Second Grace Delay:** Exchanges sometimes take `1–3` seconds after `12:00:00Z` to finalize OHLCV aggregation. Therefore, `latest_expected_closed_bar_open()` (`src/bot/runtime/runner.py`) subtracts `grace_seconds = 5` before flooring to the `4h` grid:
  ```python
  latest_ready_close_epoch = int(now.timestamp()) - grace_seconds
  open_epoch = ((latest_ready_close_epoch // tf_sec) - 1) * tf_sec
  ```
  So at `12:00:02Z`, the actionable closed bar is still `04:00:00Z` (`[04:00, 08:00)`). At `12:00:05Z`, `08:00:00Z` (`[08:00, 12:00)`) becomes closed and actionable. `filter_closed_candles()` drops any still-forming current candle before indicators ever see it.

### 2.3 Structural Anti-Lookahead: `MarketView` and `.shift(1)`
Look at how `donchian_upper()` (`src/bot/strategy/indicators.py`) is written:
```python
def donchian_upper(high: pd.Series[float], period: int = 20) -> pd.Series[float]:
    return high.astype("float64").shift(1).rolling(window=period, min_periods=period).max()
```
Why `.shift(1)`? Because we ask: *"Did today's `close` break above the highest `high` of the **prior** 20 bars?"* Without `.shift(1)`, the rolling window would include the current bar's `high[t]`, and since `close[t] <= high[t]` by definition of a candle, `close[t] > max(high[t-19..t])` would be mathematically impossible (`False` forever)!

Similarly, `MarketView.from_dataframe(..., decision_bar_ts)` truncates any DataFrame strictly to `timestamp <= decision_bar_ts` and rejects duplicate or out-of-order timestamps.

> **Engineering Trade-off ($O(N^2)$ vs $O(N)$):** During a 6-year backtest (`15,184` `4h` bars), calling `MarketView.from_dataframe()` and recomputing EMAs from scratch on every single bar takes $O(N^2)$ work (`~115 million` row scans). `BacktestSimulator.run()` avoids this by calling `_precompute_snapshots(df, config)` **once** in $O(N)$ using strictly causal indicators (`EMA`, `Wilder ATR`, shifted `Donchian`), and then passing lightweight `MarketView.for_snapshot()` wrappers to `TrendFollowingStrategy.evaluate()`. Both paths produce bit-identical `IndicatorSnapshot`s, verified in unit tests.

### 2.4 Missing Bars & Real-World API Adaptation
- **Why we never forward-fill live candles:** If an exchange outage leaves a gap, copying the previous candle (`ffill`) creates a flat bar (`TR = 0`), collapsing `ATR(14)` downward and artificially shrinking stop distances (which inflates position sizes!). Instead, `TradingDaemon.process_bar()` runs `validate_ohlcv_frame(allow_gaps=False)`. On any gap or corrupt candle, that symbol is placed in `entry_blocked_symbols`, a single deduplicated `DATA_GAP` warning fires per `(symbol, bar_ts)`, and the daemon continues polling up to `entry_freshness_minutes` (`15m`) before marking the bar exhausted.
- **Bybit vs. Binance Vision in Practice:** During development, `api.bybit.com` failed DNS resolution in the local Windows environment, whereas Binance's public keyless endpoint `https://data-api.binance.vision` worked reliably. Thus `BinanceVisionDataAdapter` (`src/bot/adapters/binance_vision_data.py`) was built to supply public OHLCV history and Shadow quotes (`/api/v3/klines`, `/api/v3/depth`, `/api/v3/ticker/bookTicker`).
  - *Real-world API quirk discovered along the way:* Binance started encoding historical `/api/v3/klines` timestamps in **16-digit microseconds** alongside older 13-digit milliseconds, so `_parse_binance_ts()` checks `if ts_num > 1e14: ts / 1_000_000 else ts / 1_000`.
  - *Important gap to know:* Because `BinanceVisionDataAdapter` is market-data-only (`load_markets()` raises `NotImplementedError`), running `bot run --mode shadow --source binance` injects static `default_bybit_spot_rules()` into `ShadowExchangePort`, and timestamps `OrderBookSnapshot`/`TickerSnapshot` with local `datetime.now(UTC)`. Additionally, `check_stablecoin_depeg()` (checking `USDC/USDT` `±2%` deviation) is only implemented on `CcxtExchangePort`, so it is a silent no-op in Shadow/Backtest.

---

## Lecture 3: Signal Rules, Position Sizing & Exact `Decimal` Accounting

### 3.1 The Complete Signal Flow (`TrendFollowingStrategy`)
At each closed bar `t` (after `warmup_bars = 250` so `EMA(200)` has stabilized):
1. **Exits are always evaluated first** (if `position is not None`):
   - Trigger `EXIT (TRAILING_STOP)` if `close[t] <= position.stop_price`.
   - Else trigger `EXIT (DONCHIAN_EXIT)` if `close[t] < min(low[t-10 : t-1])`.
   Evaluating exits before entries ensures freed cash is visible and prevents churning.
2. **Entries are evaluated only if flat** (`position is None`):
   - Check stop cooldown (`utc_bar_ts < cooldown_until_bar_ts[symbol]`). A `3`-bar (`12h`) cooldown is attached after `TRAILING_STOP` / `INTRABAR_STOP` exits (not after `DONCHIAN_EXIT`) to stop rapid re-entry churn in choppy ranges.
   - Require `ATR(14)[t] > 0` (prevents division by zero in sizing).
   - Entry triggers when **both** conditions hold:
     $$\text{close}[t] > \text{DonchianUpper}_{20}[t] \quad \land \quad \text{EMA}_{50}[t] > \text{EMA}_{200}[t]$$
3. **Deterministic Ranking:** If both `BTC/USDT` and `ETH/USDT` break out on the same bar, candidates are sorted by descending normalized momentum `(close - EMA50) / ATR14`, breaking ties lexicographically by symbol (`"BTC/USDT"` < `"ETH/USDT"`).

### 3.2 Walkthrough: Sizing a Trade by Volatility (`RiskManager.size_entry`)
Instead of allocating fixed dollar amounts (e.g., "\$5,000 per trade"), we size so **every trade loses ~`1%` of account equity if its initial stop hits**. Let's trace concrete numbers:

Suppose:
- Account equity $E = 10,000\text{ USDT}$, free cash $= 10,000\text{ USDT}$, `BTC/USDT` `best_ask = 50,000 USDT`, `ATR(14) = 1,000 USDT`.
1. **Risk Budget & Stop Distance:**
   - `risk_budget = 10,000 * 0.01 = 100 USDT` (`risk_per_trade_pct = 0.01`).
   - `stop_distance = 2.5 * 1,000 = 2,500 USDT` (`atr_initial_stop_mult = 2.5`).
   - `initial_stop = bar_close - 2,500 = 47,500 USDT`.
   - `raw_qty = 100 / 2,500 = 0.04 BTC` (`2,000 USDT` notional = `20%` of portfolio).
   *(Notice how neat that is: if BTC drops `2,500` per coin to the initial stop, `0.04 * 2,500 = 100 USDT` = exact `1%` equity loss!)*
2. **Low-Volatility Safety Cap:** Suppose `ATR(14)` were super tiny (`200 USDT`), so `raw_qty` wanted `0.20 BTC` (`10,000 USDT` = `100%` of capital). `size_entry()` clamps allowed notional against three strict caps:
   - **Single-position cap:** $E \times 0.50 = 5,000\text{ USDT}$.
   - **Portfolio deployed cap:** $(E \times 0.95) - \text{currently\_deployed} - \text{reserved\_additional}$.
   - **Cash reserve floor:** $\text{free\_cash} - \text{reserved\_additional} - (E \times 0.05)$ (always keeps `5%` USDT buffer uninvested).
   So `allowed_notional = min(max_pos_cap, max_deploy_cap, cash_cap)` caps `0.20 BTC` safely down to `0.10 BTC` (`5,000 USDT`).
3. **Quantization & Filter Safety (`bot.domain.precision`):**
   - `quantize_qty` always **floors** (`ROUND_DOWN`) to `step_size` (`0.000001` BTC). Why never round up? Rounding up `0.0000004 BTC` could exceed `free_cash` or push notional above the `50%` cap and cause Bybit to reject with `InsufficientFunds`.
   - `validate_order_filters` checks `qty >= min_amount` AND `qty * quant_price >= min_cost * 1.05` (`min_cost_safety_mult`). That `5%` margin prevents entering trades so close to Bybit's `min_cost` (`5 USDT`) that a tiny dip makes exit impossible later!
4. **Pre-Trade Liquidity Sanity (`check_liquidity_guard`):** Before sizing proceeds, `OrderBookSnapshot` must pass `spread_pct <= 0.003` (`30 bps`) and `|mid - bar_close| / bar_close <= 0.015` (`1.5%`). If a flash crash or thin order book spikes the spread on bar close, entry is skipped cleanly.

### 3.3 Why Exact `Decimal` and Spot Fee/Dust Rules Are Mandatory
In binary floating point (`float`), `0.1 + 0.2 = 0.30000000000000004`. Over hundreds of fills, float drift causes local position sums to mismatch exchange wallets by `1e-9 BTC`, triggering reconciliation errors or `InsufficientFunds` when selling `100%` of a position.

Even worse is the **Spot Buy Fee Asset Trap**:
- When you BUY `0.100000 BTC` on Bybit Spot, Bybit typically charges its `10 bps` (`0.10%`) commission in the **base asset** (`BTC`), so your wallet actually receives only `0.099900 BTC`!
- A naive bot records `position.qty = 0.100000`, then tries to SELL `0.100000` on exit -> **REJECTED (`InsufficientFunds`)** -> infinite retry loop while the market crashes!

Look at `PortfolioState._apply_buy_fill()` (`src/bot/domain/portfolio.py`) to see how this codebase solves it:
```python
base_fee = fill.fee_amount if fill.fee_asset == fill.symbol.base else _ZERO
net_base = fill.qty - base_fee
```
And on exit (`_apply_sell_fill()`), if a partial fill or rounding leaves residual base below `min_amount` or `min_cost` (e.g., `0.00001 BTC` worth `\$0.50`, unsellable on Bybit), `PortfolioState` moves that residue into `portfolio.dust[symbol]` (`DustBalance`) and removes `Position`, cleanly closing the logical trade without infinitely retrying unsellable dust!

### 3.4 How the Chandelier Stop Ratchets Upward
On every subsequent bar close while open (`RiskManager.update_trailing_stop`), the stop updates monotonically:
```python
new_highest = max(position.highest_close, close_val)
candidate = max(_ZERO, new_highest - (self._config.atr_trailing_stop_mult * atr_val))  # 3.0 * ATR14
# inside Position.with_trailing_stop:
stop_price = max(self.stop_price, candidate)
```
Even if volatility spikes (`ATR(14)` widens so `highest_close - 3 * ATR` drops), `max(self.stop_price, candidate)` guarantees your stop **never moves backward**.

---

## Lecture 4: Order Management Systems (OMS) & Distributed Failure Modes

### 4.1 The Distributed Systems Problem: Ambiguous Timeouts
Consider sending a limit BUY over HTTP to Bybit (`exchange.create_order()`). Suppose a router drops the response packet and CCXT raises `RequestTimeout`. There are **two completely opposite realities**:
1. The request died before reaching Bybit's matching engine (you hold `0 BTC`).
2. Bybit matched your order `10ms` ago and dropped the response on the way back (you already hold `0.1 BTC`!).

If your bot blindly retries `create_order()` on timeout, Reality #2 **doubles your exposure**. If your bot gives up and forgets it, Reality #2 leaves an **untracked position with no stop-loss**.

### 4.2 How `ExecutionEngine` Guarantees Idempotency
`ExecutionEngine.execute_proposal()` (`src/bot/execution/oms.py`) defeats this via a strict four-step protocol:

1. **Deterministic Intent Identity (`clientOrderId`):**
   `make_client_order_id()` deterministically encodes mode, symbol, bar timestamp, side, and sequence into at most 36 characters (Bybit's `orderLinkId` cap):
   e.g. `tb-lv-BTCUSDT-1770940800-b-01`.
   If `execute_proposal()` is ever called twice for the same intent (e.g. process crash & restart), querying `repo.get_order(cid)` immediately returns the persisted local outcome without touching the exchange again.

2. **Write-Ahead Intent Persistence:**
   Before making *any* network call:
   - Reserve `qty * limit_price` (clamped if collar exceeds cash) inside `PortfolioState`.
   - Persist `OrderStatus.CREATED` to SQLite (`upsert_order`).
   - Transition to `OrderStatus.SUBMITTING` and persist again.

3. **Marketable Limit Collar + TTL Poll + Cancel Recovery:**
   Instead of unprotected `MARKET` orders (which can wipe out thin books during flash wicks), normal entries/exits place `GTC` `LIMIT` orders crossed slightly through the spread (`best_ask * 1.002` for BUY, `best_bid * 0.998` for SELL, i.e., `±20 bps` collar).
   - If `create_order()` throws `RequestTimeout`, transition cleanly to `UNKNOWN_NEEDS_RECONCILE`, immediately query `fetch_order_by_client_id(cid)` (never blindly retry `create_order`!), and if still missing, set `reconciliation_halted = "true"` in SQLite so automated entries freeze until reconciled.
   - If still `OPEN` / `PARTIALLY_FILLED`, poll every `2s` up to `15s` (`order_ttl_seconds = 15`), then send `cancel_order()`.

4. **Bybit UTA (`v5`) Real-World Quirks (`CcxtExchangePort`):**
   - Bybit's `fetch_order("", symbol)` raises `ArgumentsRequired` when searching without Bybit's internal `orderId`. So `CcxtExchangePort.fetch_order_by_client_id()` queries `fetch_open_orders` and `fetch_closed_orders` with `{"orderLinkId": client_order_id}`.
   - Bybit `/v5/order/cancel` only echoes IDs without `filled` qty or final `status`. Therefore `cancel_order()` detects empty/unknown cancel acks and immediately follows up with `fetch_order_by_client_id()` to capture late partial fills cleanly.
   - Similarly, if CCXT returns `filled > 0` with an empty `trades` array, `_apply_exchange_result` calls `fetch_fills_for_order()` (`fetch_my_trades(..., limit=50)`). *(Note: if more than 50 fills occurred on that pair before reconciliation runs, older partial fills beyond the 50-trade window could be missed—a real limitation of stateless REST polling.)*

### 4.3 Multi-Layered Stop Protection & Honest Spec Gaps
Notice a subtle but vital difference across modes in the current codebase:
- **`BacktestSimulator`:** Exits intrabar immediately on any candle where `bar.low <= pos.stop_price` at `min(open, stop_price) * (1 - slippage)`.
- **`TradingDaemon` (Shadow / Live):** Evaluates `close <= stop_price` on `4h` bar close, **plus** runs `check_intrabar_emergency()` between bars (every `60s` heartbeat wake), **plus** optionally places an exchange-resident `STOP_LIMIT` (`orderFilter="StopOrder"`) on Bybit when `enable_exchange_hard_stop = true` (`config/live.toml`).
- **Two important caveats in code:**
  1. `check_intrabar_emergency()` adds an explicit **50% cushion heuristic** (`emergency_floor = stop_price - 0.5 * max(avg_entry - stop_price, stop_price * 0.02)`, `seq=98`, `bar_ts=utc_now`) so transient intrabar noise doesn't trigger emergency liquidation right above the software stop, whereas exchange-resident `STOP_LIMIT` triggers at **`2.0x`** initial risk distance (`seq=90`).
  2. Under `ShadowExchangePort`, resting `STOP_LIMIT` orders lock your simulated base balance (`used`), **but `ShadowExchangePort` does not simulate intrabar stop triggers**—it only tests placement, balance locking, and clean pre-exit cancellation (`cancel_protective_stops()`).

---

## Lecture 5: State Persistence, Crash Recovery & Reconciliation

### 5.1 Why SQLite WAL + `BEGIN IMMEDIATE`?
In `SqliteStateRepository` (`src/bot/storage/sqlite_repo.py`):
- **`PRAGMA journal_mode=WAL;`** (Write-Ahead Logging) allows readers (`bot status`, `bot export-ledger`, daily online `.backup` scripts) to inspect the DB cleanly **without** blocking the daemon, and gives atomic crash recovery.
- **`BEGIN IMMEDIATE` (`isolation_level=None`):** Standard Python `sqlite3` defers acquiring write locks until the first `INSERT`/`UPDATE`, which can cause deadlocks under concurrent access. Explicit `BEGIN IMMEDIATE` fails fast or waits up to `busy_timeout=5000ms` cleanly.
- **Hybrid Audit + Snapshot Design:** Tables `orders`, `fills`, `runs`, and `equity_snapshots` are **append-only / immutable history** for audit and CSV tax export (`bot export-ledger`), while `positions`, `dust_balances`, `cooldowns`, and `system_flags` hold the latest authoritative state rewritten atomically inside one `BEGIN IMMEDIATE` transaction in `save_portfolio_state()`. Schema changes are versioned in `migrations.py` (`001` base schema, `002` `orders.stop_price`).

### 5.2 How `reconcile_state()` Detects Drift on Startup and Every Bar
`reconcile_state()` (`src/bot/execution/reconcile.py`) runs at `TradingDaemon.startup()` **and before every `4h` bar evaluation**:
1. Resolves any locally active orders (`CREATED`, `SUBMITTING`, `OPEN`, `PARTIALLY_FILLED`, `UNKNOWN_NEEDS_RECONCILE`) against live exchange orders and applies any missing fills. (And for reconciled terminal BUYs, releases leftover `reserved_usdt`.)
2. Verifies zero untracked `OPEN` exchange orders exist (`UNTRACKED_EXCHANGE_OPEN_ORDER`).
3. Compares `portfolio` expected `(position.qty + dust.qty)` against `exchange.fetch_balance().total` (tolerating up to `rules.min_amount` for base assets, and `quote_tolerance_usdt = Decimal("1.0")` USDT for quote).
4. **Strict HALT Policy:** If *any* mismatch occurs, sets persistent flag `reconciliation_halted = "true"`, emits a `CRITICAL` alert, and freezes new entries rather than silently overwriting local state with exchange balances.

> **Subtle Gap Found in Code:** When an exchange-resident `STOP_LIMIT` hard stop fills offline and is recovered by `reconcile_state()`, line 81 calls `working_portfolio.apply_fill(fill, rules)` with `stop_exit_cooldown_until=None`, meaning an offline hard-stop fill closes the position cleanly *without* enforcing the `3`-bar cooldown window on the next bar.

### 5.3 Circuit Breakers & Persistent Kill-Switch
`RiskManager.evaluate_circuit_breakers()` monitors three account protections:
- **Daily Loss Pause (`-3.0%` from UTC midnight equity):** Blocks new `ENTER` signals until the next UTC day (`_warned_daily_pause_date` avoids spam alerts).
- **Consecutive Exchange Rejections (`>= 5`):** Halts new entries so malformed orders or API issues don't spin endlessly.
- **Max Drawdown Kill-Switch (`-15.0%` from rolling `equity_hwm`):** Calls `flatten_all()` (cancels protective stops + all open orders, emergency-liquidates non-dust holdings at `±50 bps` collar with `seq=99`), and writes `kill_switch_active = "true"` into SQLite `system_flags`. Even if `systemd` restarts the daemon 10 times, `startup()` sees `kill_switch_active = "true"` and stays halted until an operator manually inspects and clears it per `docs/RUNBOOKS.md`.

---

## Lecture 6: Backtesting Rigor, Overfitting Guards & Shadow Parity

### 6.1 Realistic Friction Modeling
Optimistic backtests lie by assuming fills happen at the signal bar's exact `close` with zero spread or fees. Here:
- **`fill_on="next_open"` (Research default):** Signals emitted at bar `[i]` close execute at bar `[i+1]` `open * (1 ± 5 bps)` slippage + `10 bps` fee = **`15 bps` one-way (`30 bps` round-trip)** friction.
- **Conservative Intrabar Stop:** If `bar.low <= stop_price`, backtest assumes fill at `min(bar.open, stop_price) * (1 - 5 bps)` (capturing gap-down openings cleanly).

### 6.2 Empirical Evidence & Honest Caveats (`2020–2026` Real Run)
Testing against real synced Binance `4h` data (`2020-01-01` to `2026-12-05`, `15,184` bars in `runs/validation_2020_2026/`):
- **Full Sample (`10,000` -> `28,976.03 USDT`):** `189.76%` return (`16.58%` CAGR), **`Sharpe 1.24`**, `Sortino 1.94`, `Calmar 1.12`, **`MaxDD 14.86%`**, `272` trades (`34.19%` win rate, `PF 1.71`). Beats the 50/50 Buy-and-Hold benchmark (`Calmar 0.44`, `MaxDD 79.59%`).
- **27-Point Parameter Sensitivity (±20% plateau across Entry `16/20/24`, Exit `8/10/12`, Stop `2.0/2.5/3.0`):** `100.0%` of combinations remain profitable, and `92.6%` (`25/27`) maintain `Sharpe >= 0.8`—confirming the edge is a broad structural plateau, not a fragile curve-fit spike.
- **Honest Out-of-Sample Caveat (`>= 2024-01-01`):** Across `110` OOS trades, `PF = 1.50` and `MaxDD = 14.86%` pass cleanly, **but OOS `Sharpe = 0.96`** slightly misses the `>= 1.00` spec target in `docs/SPECIFICATION.md §7.5`, driven by sideways chop windows in late `2025–2026` (Windows 11–12 in `validation.md`). That is classic trend-following behavior in low-trend regimes, and reinforces why disciplined Shadow Burn-In and `10%`-capital Micro-Live precede full deployment.

### 6.3 How `bot parity-check` Audits Shadow Mode (`bot.runtime.parity`)
Before risking real capital, Shadow Mode runs live for 14–30 days. Then `audit_shadow_parity()`:
1. Infers the exact burn-in `[w_start, w_end]` window from Shadow SQLite `equity_snapshots` using `latest_expected_closed_bar_open()` (so execution wall-clock delays of `5s` map cleanly back to the exact `4h` candle open).
2. Replays `BacktestSimulator` over `[w_start, w_end]` with `fill_on="close"` (keeping all pre-`w_start` Parquet candles intact for `250`-bar warmup!).
3. Collects `(symbol, bar_ts, side)` events from **both** completed `BacktestResult.trades` **and** still-open positions at `w_end` (`BacktestResult.open_entry_timestamps`), ignoring resting `OrderType.STOP_LIMIT` orders.
4. Fails the audit if: signals diverge (`< 100%` parity), average realized Shadow slippage exceeds `2 * backtest_slippage_bps` (`10 bps`), any order ended `REJECTED`/`UNKNOWN_NEEDS_RECONCILE`, or `reconciliation_halted == True`.

---

## Lecture 7: Operations, Security & Extending the Codebase Safely

### 7.1 Operational Safety Stack
- **Least-Privilege Keys (`RuntimeSecrets`):** Never store secrets in `config/*.toml` (`extra="forbid"` rejects unknown fields; `structlog`'s `redact_secrets` masks tokens/signatures/webhooks recursively). On a VPS, Bybit Spot subaccount API keys must have **Spot Trade + Read ONLY** (Withdrawals & Transfers **disabled**), IP-whitelisted, in a `chmod 600 .env` file.
- **Time & Process Hygiene:** `deploy/tradingbot.service` supervises the daemon as non-root `User=tradingbot` with `Restart=on-failure`, `NoNewPrivileges=true`, and `ProtectSystem=strict`, while `chrony` keeps clock drift `< 500ms` (preventing signed API `recvWindow` rejections).
- **Safe Hot Backups:** Never `cp live.sqlite` while running (copies partial WAL frames). `deploy/backup_sqlite.sh` runs `sqlite3 "$DB_PATH" ".backup '$TMP_SNAP'"` daily at `02:15 UTC`, verifies `PRAGMA integrity_check; == "ok"`, compresses with `gzip`, and encrypts with `gpg --cipher-algo AES256`.

### 7.2 Practical Recipes for Extending TradingBot
1. **Adding a New Spot Pair (e.g., `SOL/USDT`):**
   - Update `universe` in `config/base.toml`.
   - Add its baseline `MarketRules` into `default_bybit_spot_rules()` (`src/bot/backtest/simulator.py`) so offline backtests and Binance-fed Shadow mode know its `step_size`/`tick_size`/`min_cost`.
   - Re-evaluate `max_concurrent_positions` (`2`) vs `max_position_notional_pct` (`0.50`).
2. **Adding a New Exchange Adapter:**
   - Implement `MarketDataPort` and `ExchangePort` (`src/bot/execution/ports.py`).
   - Raise `ExchangeRejectedError` on permanent validation rejections and `ExchangeTimeoutError` on ambiguous network drops—**never** auto-retry `create_order()` inside an adapter.
   - Ensure `cancel_order()` fetches final filled quantity if the exchange's cancel response omits it.
3. **Evolving Strategy Indicators or Parameters:**
   - Remember every config change automatically alters `BotConfig.config_hash()` (`SHA-256`) stored on runs and reports.
   - Always mirror indicator changes inside both `TrendFollowingStrategy.compute_indicators()` and `_precompute_snapshots()` in `BacktestSimulator`.
4. **Adding Database Columns/Tables:**
   - Never edit `_MIGRATION_001_SQL` or `_MIGRATION_002_SQL` in `src/bot/storage/migrations.py`. Append `(3, _MIGRATION_003_SQL)` to `MIGRATIONS` so existing `shadow.sqlite` / `live.sqlite` files upgrade cleanly at startup.
