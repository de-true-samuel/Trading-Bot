# Hardening, Validation & Remaining Work Tracker

> **Purpose:** Single source of truth for everything remaining to solidify, validate, and deploy after completing engineering Phases 0–6 against [SPECIFICATION.md](SPECIFICATION.md) and [DEVELOPMENT_PHASES.md](DEVELOPMENT_PHASES.md).

---

## 1. Code Hardening Items (Phases 0–6)

| ID | Item | Status | Details & Files |
| :--- | :--- | :--- | :--- |
| **H-1** | **Bybit v5 UTA `orderLinkId` & `cancel_order` follow-up** | **Done** | Updated [ccxt_exchange.py](../src/bot/adapters/ccxt_exchange.py) so `fetch_order_by_client_id()` queries `fetch_open_orders` and `fetch_closed_orders` with `{"orderLinkId": client_order_id}` (avoiding Bybit UTA `fetch_order` `ArgumentsRequired` and empty `orderId=""`), and `cancel_order()` passes `id=None` when canceling by `orderLinkId` and follows up with `fetch_order_by_client_id()` to capture partial fills and final status. |
| **H-2** | **`DATA_GAP` & daily-pause alert deduplication** | **Done** | Updated [runner.py](../src/bot/runtime/runner.py) (`_warn_gap_once`, `_exhausted_gap_bars`, `_warned_daily_pause_date`) so persistent candle gaps or validation errors emit at most **one** `WARNING` alert per `(symbol, bar_ts)` and stop re-polling once past `entry_freshness_minutes` (while still executing `check_intrabar_emergency` and `ping_heartbeat`). |
| **H-3** | **Shadow Mode local data source & crash-restart order state** | **Done** | Added `--source bybit\|binance` on `bot run` in [cli.py](../src/bot/cli.py) and `market_rules` fallback in [shadow_exchange.py](../src/bot/adapters/shadow_exchange.py) so Shadow Mode can run locally via `BinanceVisionDataAdapter` using `default_bybit_spot_rules`, plus `ShadowExchangePort.sync_from_state()` wired into [runner.py](../src/bot/runtime/runner.py) `startup()` to rehydrate active SQLite orders and locked balances across restarts. |
| **H-4** | **Optional exchange-resident hard stop-loss (`2x` risk)** | **Done** | Added `OrderType.STOP_LIMIT`, SQLite migration `002` (`orders.stop_price`), `enable_exchange_hard_stop` / `hard_stop_risk_mult` / `hard_stop_limit_collar_pct` in [config.py](../src/bot/config.py) (enabled in [live.toml](../config/live.toml)), `place_protective_stop()` / `cancel_protective_stops()` in [oms.py](../src/bot/execution/oms.py), Bybit `StopOrder` support in [ccxt_exchange.py](../src/bot/adapters/ccxt_exchange.py), and pre-exit cancel wiring in [runner.py](../src/bot/runtime/runner.py) & [flatten.py](../src/bot/execution/flatten.py). |

---

## 2. Validation & Toolchain Items Remaining

| ID | Item | Status | Details & Acceptance Criteria |
| :--- | :--- | :--- | :--- |
| **V-1** | **CLI `--validate` & real 2020–2026 IS/OOS + sensitivity run** | **Done** | Added `write_validation_artifacts()` in [report.py](../src/bot/backtest/report.py) and `--validate` / `--split-date` on `bot backtest` in [cli.py](../src/bot/cli.py). Executed on 2020–2026 Binance `4h` data ([validation.md](../runs/validation_2020_2026/validation.md)): IS `Sharpe 1.42` / `PF 1.99` (`162` trades); OOS (2024+) `Sharpe 0.96` / `PF 1.50` / `MaxDD 14.86%` (`110` trades); ±20% sensitivity `100.0%` profitable and `92.6%` `Sharpe >= 0.8`. *(Note: OOS Sharpe `0.96` is slightly below `1.00` due to 2025-H2–2026 chop.)* |
| **V-2** | **Bybit Testnet live order drill (`@pytest.mark.network`)** | **Code Ready (Live Run Blocked)** | Implemented `test_bybit_testnet_order_lifecycle_smoke()` in [test_network_bybit.py](../tests/integration/test_network_bybit.py) testing `create_order`, `fetch_order_by_client_id`, `cancel_order`, and `fetch_balance`. Live execution remains pending until run from a host/network resolving Bybit Testnet with `BYBIT_TESTNET=true` and Testnet API keys. |
| **V-3** | **Sync `uv.lock` with `pytest-cov`** | **Done** | Bounded `requires-python = ">=3.12,<3.15"` in [pyproject.toml](../pyproject.toml), synced `uv.lock` (`coverage v7.18.0`, `pytest-cov v7.1.0`), verified `uv lock --check`, and removed `--no-sync` from [Makefile](../Makefile) and [.pre-commit-config.yaml](../.pre-commit-config.yaml). |

---

## 3. Phases 7 & 8 — Burn-In, Ops Artifacts & Production Rollout

| ID | Item | Phase | Details |
| :--- | :--- | :--- | :--- |
| **O-1** | **Alerting credentials & Shadow Burn-In (14–30 days)** | Phase 7 (Ready) | Added [.env.example](../.env.example) and `bot preflight` in [cli.py](../src/bot/cli.py) (verifies config, secrets, SQLite, OS lock, live feed, and `--send-test-alert`). Live `bot preflight --config config/shadow.toml --source binance` and 1-cycle smoke run `bot run --mode shadow --source binance --config config/shadow.toml --max-cycles 1` passed against live `data-api.binance.vision`. Remaining: copy `.env.example` → `.env` with Telegram/Discord/heartbeat credentials and keep `bot run --mode shadow` running for 14–30 days. |
| **O-2** | **Shadow-vs-Backtest parity check** | Phase 7 | **Done.** Implemented `audit_shadow_parity()` in [parity.py](../src/bot/runtime/parity.py), `BacktestResult.open_entry_timestamps` tracking in [simulator.py](../src/bot/backtest/simulator.py), `bot parity-check` CLI command (`--config`, `--source`, `--sync-first`, `--out`) in [cli.py](../src/bot/cli.py), and integration tests in [test_shadow_parity.py](../tests/integration/test_shadow_parity.py) verifying 100% signal parity, slippage <= `2x` backtest model, reconciliation halt detection, and `parity.json`/`parity.md` artifact output. |
| **O-3** | **Deployment & ops repository artifacts** | Phase 8 | **Done.** Added [tradingbot.service](../deploy/tradingbot.service), [tradingbot-shadow.service](../deploy/tradingbot-shadow.service), [backup_sqlite.sh](../deploy/backup_sqlite.sh), [tradingbot-backup.service](../deploy/tradingbot-backup.service), [tradingbot-backup.timer](../deploy/tradingbot-backup.timer), [README.md](../README.md), [RUNBOOKS.md](../docs/RUNBOOKS.md), and artifact/backup validation tests in [test_ops_artifacts.py](../tests/unit/test_ops_artifacts.py). |
| **O-4** | **VPS, NTP & Bybit Spot subaccount setup** | Phase 8 | Provision Linux VPS in a Bybit-eligible region with `chrony` NTP (`clock drift < 500ms`), create a dedicated Spot-only Bybit subaccount, bind IP-whitelisted **Spot Trade + Read ONLY** API keys (withdrawals & transfers disabled) into `.env` (`chmod 600`). |
| **O-5** | **Micro-Live (10% capital, 30 days) → Full Capital** | Phase 8 | Run `bot run --mode live --config config/live.toml` at 10% target capital for 30 days, audit live `implementation_shortfall_bps` and fee/balance reconciliation, then scale subaccount funding to 100%. |
