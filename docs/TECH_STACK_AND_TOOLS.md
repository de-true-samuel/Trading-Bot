# Tech Stack & Development Tools Reference

> **Purpose:** Complete catalog of every programming language, runtime library, standard-library facility, testing/static-analysis tool, data format, external API, and deployment/operations utility used to build, verify, and operate **TradingBot**, together with its exact version and role in the repository.

---

## Table of Contents

1. [Language, Environment & Packaging](#1-language-environment--packaging)
2. [Core Runtime Python Libraries](#2-core-runtime-python-libraries)
3. [Python Standard Library Pillars](#3-python-standard-library-pillars)
4. [Testing, Linting, Type-Checking & Automation Toolchain](#4-testing-linting-type-checking--automation-toolchain)
5. [External Exchanges, Data Feeds & Alerting APIs](#5-external-exchanges-data-feeds--alerting-apis)
6. [Configuration, Storage & Reporting Formats](#6-configuration-storage--reporting-formats)
7. [Production Infrastructure, Supervision & Backup Stack](#7-production-infrastructure-supervision--backup-stack)
8. [Documentation Layout (`docs/`)](#8-documentation-layout-docs)

---

## 1. Language, Environment & Packaging

| Tool / Spec | Version / Config | Used For |
| :--- | :--- | :--- |
| **Python** | `>= 3.12, < 3.15` (`.python-version` pinned to `3.14`; verified on `3.14.3`) | Primary implementation language supporting modern PEP 695/type union syntax, `tomllib`, and strict type annotations across `src/bot/` and `tests/`. |
| **`uv`** | `0.12.13` (`uv.lock`) | Fast deterministic dependency resolution, virtual environment management (`.venv/`), lockfile verification (`uv lock --check`), and command execution (`uv run ...`). |
| **`hatchling`** | Build backend in `pyproject.toml` | PEP 517 Python package build backend bundling `src/bot` and exposing the `bot = "bot.cli:app"` console script entrypoint. |
| **PEP 561 `py.typed`** | `py.typed` marker | Marks the `bot` package as typed for downstream static type checkers. |
| **`src/` layout** | `src/bot/` | Prevents accidental imports from the repository root and enforces clean package boundaries during tests. |

---

## 2. Core Runtime Python Libraries

All direct runtime dependencies declared in [pyproject.toml](../pyproject.toml) (`[project.dependencies]`) with their locked/installed versions:

| Library | Installed Version | Modules Using It | Purpose in TradingBot |
| :--- | :--- | :--- | :--- |
| **`ccxt`** | `4.5.93` | `bot.adapters.ccxt_market_data`, `bot.adapters.ccxt_exchange` | Unified crypto exchange REST adapter for Bybit Spot (`v5`/UTA): historical `fetch_ohlcv`, live order book/ticker snapshots, `load_markets()` filter metadata, Spot `create_order` (limit, market, `StopOrder`), `fetch_open_orders`/`fetch_closed_orders` by `orderLinkId`, `cancel_order`, `fetch_balance`, and built-in `enableRateLimit` throttling. |
| **`httpx`** | `0.28.1` | `bot.adapters.binance_vision_data`, `bot.alerts.notifier` | Synchronous HTTP client with explicit timeouts used in two places: (1) querying Binance's keyless `https://data-api.binance.vision` public OHLCV/ticker/depth endpoints with exponential backoff retries on `418/429/5xx`, and (2) dispatching best-effort `INFO`/`WARNING`/`CRITICAL` alerts to Telegram/Discord and GET heartbeat pings. |
| **`pydantic`** | `2.14.3` | `bot.config`, `bot.logging` | Strict frozen configuration schema (`BotConfig`, `ExchangeConfig`, `StrategyConfig`, `RiskConfig`, `ExecutionConfig`, `StorageConfig`, `ObservabilityConfig`, `BacktestConfig`) with `extra="forbid"`, numeric bound checks, cross-field `@model_validator` rules, and `SecretStr`-backed `RuntimeSecrets` to prevent accidental logging or serialization of credentials. |
| **`pandas`** | `3.1.1` | `bot.data`, `bot.strategy`, `bot.backtest` | Vectorized time-series processing (`DataFrame`/`Series`) for OHLCV validation, causal `EMA`, `ATR`, and `Donchian` indicator math, lookahead-capped `MarketView` slicing, and `50/50` buy-and-hold benchmark alignment. |
| **`pyarrow`** | `26.0.1` | `bot.data.validation`, `bot.data.storage` | Strongly-typed columnar Arrow table schema (`OHLCV_ARROW_SCHEMA`) and Snappy-compressed Parquet persistence (`data/raw/` and `data/curated/`) for historical `4h` market candles. |
| **`structlog`** | `26.1.0` | `bot.logging` + runtime/OMS/adapters | Structured UTC-timestamped logging emitting machine-parseable JSON lines (`logs/*.jsonl`) in daemon runs and formatted console logs locally, with processor-level secret redaction (`redact_secrets`). |
| **`typer`** | `0.29.1` | `bot.cli` | Operator CLI (`bot`) implementing `config-check`, `data sync`, `backtest`, `preflight`, `run`, `parity-check`, `status`, `reconcile`, `export-ledger`, and `flatten`. |

---

## 3. Python Standard Library Pillars

Key built-in Python modules relied upon for correctness, zero-I/O determinism, persistence, and OS safety:

| Module | Modules Using It | Purpose in TradingBot |
| :--- | :--- | :--- |
| **`decimal`** (`Decimal`, `ROUND_DOWN`, `localcontext`) | `bot.domain.*`, `bot.risk.*`, `bot.execution.*`, `bot.backtest.*`, `bot.storage.*` | Exact base-10 arithmetic for all prices, quantities, balances, fees, stops, PnL, `step_size`/`tick_size` quantization (`floor_to_step`), and order filter checks—eliminating binary floating-point rounding drift. |
| **`sqlite3`** | `bot.storage.sqlite_repo`, `bot.storage.migrations` | Embedded ACID transactional state store configured in `WAL` mode with `BEGIN IMMEDIATE` write locks, foreign keys, `busy_timeout=5000`, and online `.backup()` snapshot support. |
| **`datetime`** (`UTC`, `datetime`, `timedelta`, `date`) | Everywhere in `src/bot/` | Strict UTC-aware bar scheduling, candle alignment (`00/04/08/12/16/20 UTC`), grace delays, cooldown timestamps, and daily UTC loss-limit rollovers (`DTZ` lint-enforced). |
| **`tomllib` & `hashlib` & `json`** | `bot.config`, `bot.runtime.parity` | Reading hierarchical `config/*.toml` files, canonicalizing config JSON to compute deterministic SHA-256 `config_hash` provenance digests, and writing `metrics.json`/`parity.json`. |
| **`fcntl` (POSIX) / `msvcrt` (Windows)** | `bot.runtime.lock` (`InstanceLock`) | Cross-platform non-blocking exclusive OS file locking + PID recording (`runs/*.lock`) to guarantee single-instance daemon execution. |
| **`logging.handlers.TimedRotatingFileHandler`** | `bot.logging` | Midnight UTC rotating JSONL log files with automatic `14`-day retention. |
| **`csv`** | `bot.runtime.ledger` | Deterministic CSV audit export (`bot export-ledger`) joining orders, fills, and equity snapshots. |

---

## 4. Testing, Linting, Type-Checking & Automation Toolchain

Declared in [pyproject.toml](../pyproject.toml) (`[dependency-groups].dev`), [Makefile](../Makefile), and [.pre-commit-config.yaml](../.pre-commit-config.yaml):

| Tool | Installed Version | Purpose in Development |
| :--- | :--- | :--- |
| **`ruff`** | `0.17.5` | Ultra-fast linter and code formatter (`line-length = 100`, `target-version = "py312"`). Enforces rule groups `E`, `F`, `W`, `I` (import sorting), `UP`, `B`, `SIM`, `C4`, `PT` (pytest style), `RUF`, and **`DTZ`** (bans naive datetimes across the entire codebase). |
| **`mypy`** | `2.4.1` | Static type checker across `src/` and `tests/`, with strict function/generic/return checks enabled on core financial layers (`bot.domain.*`, `bot.risk.*`, `bot.execution.*`). |
| **`pandas-stubs`** | `3.1.0.261029` | Accurate type stubs for `pandas` `DataFrame`/`Series` operations under `mypy`. |
| **`pytest`** | `9.2.0` | Primary test runner (`tests/unit/`, `tests/integration/`, `tests/drills/`), configured with `--strict-markers`, `--import-mode=importlib`, and default `-m 'not network'` so offline CI stays fast and deterministic while gating live exchange drills behind `@pytest.mark.network`. |
| **`pytest-cov` / `coverage`** | `7.1.0` / `7.18.0` | Measures code coverage (`--cov=bot --cov-report=term-missing`) across domain, risk, execution, runtime, and adapters. |
| **`hypothesis`** | `6.170.15` | Property-based fuzz testing (`tests/unit/test_property_invariants.py`) proving algebraic invariants: `Decimal` portfolio cash/position/fee conservation, `floor_to_step` bounds, exposure caps never exceeded, and indicator causal/reference parity. |
| **`pip-audit`** | `2.10.1` | Audits resolved Python dependencies against known security vulnerability advisories (CVEs). |
| **`pre-commit`** | `4.7.0` | Git hooks automatically running `ruff check --fix` and `ruff format` on commit, plus full `ruff` + `mypy` + `pytest` checks before `git push`. |
| **`Makefile` & `git`** | System tools | Standardized `make lint`, `make type`, `make test`, `make check` developer shortcuts and version control / between-bar deployment tagging. |

---

## 5. External Exchanges, Data Feeds & Alerting APIs

| Service / Endpoint | Integration Adapter | Used For |
| :--- | :--- | :--- |
| **Bybit v5 Spot / Unified Trading Account (`api.bybit.com`)** | `CcxtExchangePort`, `CcxtMarketDataAdapter` | Primary live Spot broker, market metadata (`MarketRules`), order-book quotes, `orderLinkId`-keyed Spot limit/market/`StopOrder` execution, and account balance reconciliation (plus Bybit Testnet via `BYBIT_TESTNET=true`). |
| **Binance Vision Public Data API (`https://data-api.binance.vision`)** | `BinanceVisionDataAdapter` | Keyless public REST endpoints (`/api/v3/klines`, `/api/v3/ticker/bookTicker`, `/api/v3/depth`) used for historical 2020–2026 `4h` OHLCV syncing, backtesting, and Shadow Mode live market-data operation on hosts without Bybit DNS reachability. |
| **Telegram Bot API (`api.telegram.org`)** | `HttpNotifier` | Push notifications (`sendMessage`) for trade fills, `DATA_GAP` warnings, reconciliation halts, and kill-switch alerts. |
| **Discord Webhooks** | `HttpNotifier` | Alternative/redundant alert channel via webhook JSON POST (`content`). |
| **External Heartbeat / Dead-Man's Switch** | `HttpNotifier.ping_heartbeat` | Periodic GET ping (`HEARTBEAT_PING_URL`, e.g., Healthchecks.io) to detect silent process/host hangs externally. |

---

## 6. Configuration, Storage & Reporting Formats

| Format | Schema / Engine | Repository Location | Used For |
| :--- | :--- | :--- | :--- |
| **TOML** | Python `tomllib` -> `pydantic` | `config/base.toml`, `backtest.toml`, `shadow.toml`, `live.toml` | Layered, human-readable runtime parameters validated with zero unknown keys (`extra="forbid"`). |
| **`.env` dotenv** | `os.environ` / dotenv reader -> `RuntimeSecrets` | `.env.example` (template), gitignored `.env` | Environment-only storage for API keys, webhook URLs, and bot tokens (`chmod 600` in production). |
| **Apache Parquet (Snappy)** | `pyarrow` + `pandas` | `data/raw/`, `data/curated/` | Immutable raw candle chunks and validated deduplicated OHLCV historical time series. |
| **SQLite (WAL Mode)** | `sqlite3` | `runs/*.sqlite` (Schema migrations `001`, `002`) | Crash-safe OMS write-ahead ledger (`runs`, `orders`, `fills`, `positions`, `dust_balances`, `cooldowns`, `equity_snapshots`, `system_flags`). |
| **JSON Lines (`.jsonl`)** | `structlog` | `logs/*.jsonl` | Append-only structured operational telemetry with automatic secret redaction and 14-day rotation. |
| **CSV / JSON / Markdown** | Stdlib `csv`, `json`, formatters | `runs/<run>/` (`trades.csv`, `equity_curve.csv`, `metrics.json`, `summary.md`, `validation.md`, `parity.json`, `parity.md`, `ledger.csv`) | Human and machine-readable backtest reports, IS/OOS + sensitivity validations, Shadow parity audits, and tax/accounting exports. |

---

## 7. Production Infrastructure, Supervision & Backup Stack

Defined in [deploy/](../deploy/) and documented in [RUNBOOKS.md](RUNBOOKS.md):

| Tool / Utility | Configuration File(s) | Used For |
| :--- | :--- | :--- |
| **`systemd` Services** | `deploy/tradingbot.service`, `deploy/tradingbot-shadow.service` | Process supervision on Linux VPS as dedicated unprivileged user `tradingbot` (`Restart=on-failure`, `RestartSec=10`, `NoNewPrivileges=true`, `ProtectSystem=strict`, `ExecStartPre=...bot config-check`). |
| **`systemd` Timer** | `deploy/tradingbot-backup.timer`, `deploy/tradingbot-backup.service` | Schedules daily automated encrypted SQLite backups at `02:15 UTC` (`Persistent=true`). |
| **`bash` + `sqlite3` CLI** | `deploy/backup_sqlite.sh` | Runs online WAL-safe `.backup` snapshots and verifies `PRAGMA integrity_check; == "ok"` before archiving. |
| **`gzip` + `gpg` (GnuPG) + `sha256sum`** | `deploy/backup_sqlite.sh`, `docs/RUNBOOKS.md` | Compresses database backups, symmetrically encrypts with `AES256` (`--cipher-algo AES256`), generates SHA-256 checksums, and supports quarterly restore verification drills. |
| **`rclone`** (optional off-host sync) | `deploy/backup_sqlite.sh` (`OFFHOST_REMOTE`) | Uploads encrypted `.sqlite.gz.gpg` archives and `.sha256` digests to off-host object storage with 30-day local retention pruning. |
| **`chrony` / `systemd-timesyncd` NTP** | OS time-sync (`time-sync.target`) | Maintains VPS UTC clock drift `< 500ms` so signed Bybit Spot requests avoid `recvWindow` rejections and bar-close timers remain accurate. |

---

## 8. Documentation Layout (`docs/`)

All project documentation aside from the root [README.md](../README.md) is centralized inside `docs/`:

| File | Contents |
| :--- | :--- |
| [SPECIFICATION.md](SPECIFICATION.md) | Original pre-build engineering & trading decision specification (`§1`–`§13`). |
| [LECTURE_NOTES.md](LECTURE_NOTES.md) | Pedagogical, lecture-style walkthrough explaining how and why every subsystem works with concrete examples and code grounding. |
| [SYSTEM_INTERNALS.md](SYSTEM_INTERNALS.md) | High-density engineering guide mapping specs to code internals, 80/20 trade-offs, execution paths, deviations/gotchas, and modification guidance. |
| [DEVELOPMENT_PHASES.md](DEVELOPMENT_PHASES.md) | 9-phase delivery roadmap (Phases 0–8), deliverables, tests, and exit gates. |
| [PROJECT_AND_SPECIFICATION.md](PROJECT_AND_SPECIFICATION.md) | Exhaustive reference manual describing the implemented project architecture, formulas, OMS, DB schema, CLI, validation results, and rollout state. |
| [TECH_STACK_AND_TOOLS.md](TECH_STACK_AND_TOOLS.md) | This document: inventory of all languages, libraries, dev/test tools, APIs, formats, and production ops utilities. |
| [RUNBOOKS.md](RUNBOOKS.md) | Day-2 operational runbooks (health checks, emergency flatten & key revoke, reconciliation recovery, kill-switch reset, key rotation, between-bar upgrades, backup/restore drills). |
| [HARDENING_AND_REMAINING_WORK.md](HARDENING_AND_REMAINING_WORK.md) | Audit tracker of completed hardening/validation/ops deliverables (`H-1`–`H-4`, `V-1`, `V-3`, `O-2`, `O-3`) and remaining live/operator steps (`V-2`, `O-1`, `O-4`, `O-5`). |
