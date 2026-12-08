"""Typed configuration loading, validation, hashing, and secret resolution."""

from __future__ import annotations

import hashlib
import json
import os
import tomllib
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

_FROZEN_STRICT = ConfigDict(frozen=True, extra="forbid")


class ExchangeConfig(BaseModel):
    """Venue, account market type, and trading universe rules."""

    model_config = _FROZEN_STRICT

    name: Literal["bybit"] = "bybit"
    market_type: Literal["spot"] = "spot"
    quote_currency: str = Field(default="USDT", min_length=2, max_length=12)
    universe: tuple[str, ...] = ("BTC/USDT", "ETH/USDT")
    metadata_refresh_hours: int = Field(default=24, ge=1, le=168)
    stablecoin_depeg_max_pct: Decimal = Field(default=Decimal("0.02"), gt=0, le=Decimal("0.10"))

    @field_validator("universe")
    @classmethod
    def _validate_universe(cls, symbols: tuple[str, ...]) -> tuple[str, ...]:
        if not symbols:
            raise ValueError("universe must contain at least one trading pair")
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in symbols:
            sym = raw.strip().upper()
            if "/" not in sym or sym.startswith("/") or sym.endswith("/"):
                raise ValueError(f"invalid symbol format '{raw}'; expected BASE/QUOTE")
            if sym in seen:
                raise ValueError(f"duplicate symbol '{sym}' in universe")
            seen.add(sym)
            cleaned.append(sym)
        return tuple(cleaned)


class StrategyConfig(BaseModel):
    """Deterministic trend-following strategy parameters."""

    model_config = _FROZEN_STRICT

    timeframe: Literal["4h"] = "4h"
    bar_close_grace_seconds: int = Field(default=5, ge=0, le=60)
    warmup_bars: int = Field(default=250, ge=200, le=2000)
    donchian_entry_period: int = Field(default=20, ge=2, le=200)
    donchian_exit_period: int = Field(default=10, ge=2, le=200)
    ema_fast_period: int = Field(default=50, ge=2, le=500)
    ema_slow_period: int = Field(default=200, ge=5, le=1000)
    atr_period: int = Field(default=14, ge=2, le=100)
    stop_cooldown_bars: int = Field(default=3, ge=0, le=100)

    @model_validator(mode="after")
    def _validate_relationships(self) -> StrategyConfig:
        if self.ema_slow_period <= self.ema_fast_period:
            raise ValueError("ema_slow_period must be strictly greater than ema_fast_period")
        if self.warmup_bars <= self.ema_slow_period:
            raise ValueError("warmup_bars must exceed ema_slow_period for indicator stability")
        return self


class RiskConfig(BaseModel):
    """Position sizing, exposure caps, stops, and circuit breakers."""

    model_config = _FROZEN_STRICT

    risk_per_trade_pct: Decimal = Field(default=Decimal("0.01"), gt=0, le=Decimal("0.05"))
    atr_initial_stop_mult: Decimal = Field(default=Decimal("2.5"), gt=0, le=Decimal("10"))
    atr_trailing_stop_mult: Decimal = Field(default=Decimal("3.0"), gt=0, le=Decimal("15"))
    max_position_notional_pct: Decimal = Field(default=Decimal("0.50"), gt=0, le=Decimal("1.0"))
    max_total_deployed_pct: Decimal = Field(default=Decimal("0.95"), gt=0, le=Decimal("1.0"))
    min_cash_buffer_pct: Decimal = Field(default=Decimal("0.05"), ge=0, lt=Decimal("1.0"))
    max_concurrent_positions: int = Field(default=2, ge=1, le=50)
    daily_loss_limit_pct: Decimal = Field(default=Decimal("0.03"), gt=0, le=Decimal("0.20"))
    max_drawdown_pct: Decimal = Field(default=Decimal("0.15"), gt=0, le=Decimal("0.50"))
    max_consecutive_rejections: int = Field(default=5, ge=1, le=50)
    max_spread_pct: Decimal = Field(default=Decimal("0.003"), gt=0, le=Decimal("0.05"))
    max_price_deviation_pct: Decimal = Field(default=Decimal("0.015"), gt=0, le=Decimal("0.10"))
    min_cost_safety_mult: Decimal = Field(
        default=Decimal("1.05"), ge=Decimal("1.0"), le=Decimal("2")
    )

    @model_validator(mode="after")
    def _validate_buffers(self) -> RiskConfig:
        if self.max_total_deployed_pct + self.min_cash_buffer_pct > Decimal("1.0"):
            raise ValueError("max_total_deployed_pct + min_cash_buffer_pct cannot exceed 1.0")
        return self


class ExecutionConfig(BaseModel):
    """Order execution collars, timeouts, and backtest friction assumptions."""

    model_config = _FROZEN_STRICT

    limit_collar_pct: Decimal = Field(default=Decimal("0.002"), ge=0, le=Decimal("0.05"))
    emergency_collar_pct: Decimal = Field(default=Decimal("0.005"), ge=0, le=Decimal("0.10"))
    order_ttl_seconds: int = Field(default=15, ge=1, le=300)
    order_poll_interval_seconds: int = Field(default=2, ge=1, le=60)
    entry_freshness_minutes: int = Field(default=15, ge=1, le=120)
    backtest_fee_bps: Decimal = Field(default=Decimal("10"), ge=0, le=Decimal("100"))
    backtest_slippage_bps: Decimal = Field(default=Decimal("5"), ge=0, le=Decimal("100"))
    enable_exchange_hard_stop: bool = False
    hard_stop_risk_mult: Decimal = Field(default=Decimal("2.0"), ge=Decimal("1.0"), le=Decimal("5"))
    hard_stop_limit_collar_pct: Decimal = Field(
        default=Decimal("0.01"), ge=Decimal("0"), le=Decimal("0.10")
    )

    @model_validator(mode="after")
    def _validate_polling(self) -> ExecutionConfig:
        if self.order_poll_interval_seconds > self.order_ttl_seconds:
            raise ValueError("order_poll_interval_seconds cannot exceed order_ttl_seconds")
        return self


class StorageConfig(BaseModel):
    """Filesystem paths for market data, SQLite persistence, logs, and locks."""

    model_config = _FROZEN_STRICT

    raw_data_dir: Path = Path("data/raw")
    curated_data_dir: Path = Path("data/curated")
    runs_dir: Path = Path("runs")
    db_path: Path = Path("runs/tradingbot.sqlite")
    log_file: Path = Path("logs/bot.jsonl")
    lock_file: Path = Path("runs/bot.lock")


class ObservabilityConfig(BaseModel):
    """Logging, heartbeat, and alert delivery parameters."""

    model_config = _FROZEN_STRICT

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_json: bool = True
    log_retention_days: int = Field(default=14, ge=1, le=365)
    heartbeat_interval_seconds: int = Field(default=60, ge=5, le=3600)
    alert_timeout_seconds: int = Field(default=5, ge=1, le=30)


class BacktestConfig(BaseModel):
    """Simulation initial capital, historical data source, and bar fill convention."""

    model_config = _FROZEN_STRICT

    initial_equity_usdt: Decimal = Field(default=Decimal("10000"), gt=0)
    fill_on: Literal["next_open", "close"] = "next_open"
    data_source: Literal["bybit", "binance"] = "bybit"


class BotConfig(BaseModel):
    """Top-level immutable configuration for a bot run."""

    model_config = _FROZEN_STRICT

    mode: Literal["backtest", "shadow", "live"] = "shadow"
    exchange: ExchangeConfig = Field(default_factory=ExchangeConfig)
    strategy: StrategyConfig = Field(default_factory=StrategyConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    observability: ObservabilityConfig = Field(default_factory=ObservabilityConfig)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)

    def config_hash(self) -> str:
        """Return a deterministic SHA-256 hex digest of this configuration."""
        canonical = json.dumps(
            self.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class RuntimeSecrets(BaseModel):
    """Sensitive credentials loaded exclusively from environment / .env."""

    model_config = _FROZEN_STRICT

    bybit_api_key: SecretStr | None = None
    bybit_api_secret: SecretStr | None = None
    bybit_testnet: bool = False
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = None
    discord_webhook_url: SecretStr | None = None
    heartbeat_ping_url: SecretStr | None = None


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, val in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(val, dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def _read_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"configuration file not found: {path}")
    with path.open("rb") as fh:
        return tomllib.load(fh)


def load_config(
    config_path: Path,
    base_path: Path | None = Path("config/base.toml"),
) -> BotConfig:
    """Load and validate a BotConfig, layering overrides onto base.toml."""
    override_data = _read_toml(config_path)
    if base_path is not None and base_path.resolve() != config_path.resolve():
        base_data = _read_toml(base_path)
        raw = _deep_merge(base_data, override_data)
    else:
        raw = override_data
    return BotConfig.model_validate(raw)


def _parse_env_file(env_file: Path) -> dict[str, str]:
    parsed: dict[str, str] = {}
    if not env_file.is_file():
        return parsed
    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key:
            parsed[key] = value
    return parsed


def load_secrets(env_file: Path | None = Path(".env")) -> RuntimeSecrets:
    """Load runtime credentials from OS environment with .env fallback."""
    file_vars = _parse_env_file(env_file) if env_file is not None else {}

    def get_var(name: str) -> str | None:
        val = os.environ.get(name)
        if val is None:
            val = file_vars.get(name)
        if val is None or val == "":
            return None
        return val

    def get_secret(name: str) -> SecretStr | None:
        val = get_var(name)
        return SecretStr(val) if val is not None else None

    testnet_raw = (get_var("BYBIT_TESTNET") or "false").lower()
    if testnet_raw not in {"true", "false", "1", "0", "yes", "no"}:
        raise ValueError(f"invalid boolean for BYBIT_TESTNET: {testnet_raw!r}")

    return RuntimeSecrets(
        bybit_api_key=get_secret("BYBIT_API_KEY"),
        bybit_api_secret=get_secret("BYBIT_API_SECRET"),
        bybit_testnet=testnet_raw in {"true", "1", "yes"},
        telegram_bot_token=get_secret("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=get_var("TELEGRAM_CHAT_ID"),
        discord_webhook_url=get_secret("DISCORD_WEBHOOK_URL"),
        heartbeat_ping_url=get_secret("HEARTBEAT_PING_URL"),
    )
