from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from bot.config import BotConfig, load_config, load_secrets


@pytest.mark.parametrize(
    ("path", "expected_mode"),
    [
        (Path("config/base.toml"), "shadow"),
        (Path("config/backtest.toml"), "backtest"),
        (Path("config/shadow.toml"), "shadow"),
        (Path("config/live.toml"), "live"),
    ],
)
def test_load_repo_configs(path: Path, expected_mode: str) -> None:
    cfg = load_config(path)
    assert cfg.mode == expected_mode
    assert cfg.exchange.name == "bybit"
    assert cfg.exchange.universe == ("BTC/USDT", "ETH/USDT")
    assert cfg.strategy.timeframe == "4h"
    assert cfg.risk.risk_per_trade_pct == Decimal("0.01")


def test_config_hash_is_deterministic_and_sensitive() -> None:
    cfg_a = load_config(Path("config/shadow.toml"))
    cfg_b = load_config(Path("config/shadow.toml"))
    cfg_live = load_config(Path("config/live.toml"))

    assert cfg_a.config_hash() == cfg_b.config_hash()
    assert len(cfg_a.config_hash()) == 64
    assert cfg_a.config_hash() != cfg_live.config_hash()


def test_unknown_key_and_secrets_rejected_in_toml(tmp_path: Path) -> None:
    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text('bybit_api_key = "should-not-be-here"\n', encoding="utf-8")

    with pytest.raises(ValidationError):
        load_config(bad_toml, base_path=Path("config/base.toml"))


def test_config_is_immutable() -> None:
    cfg = BotConfig()
    with pytest.raises(ValidationError):
        cfg.mode = "live"


@pytest.mark.parametrize(
    "toml_body",
    [
        '[risk]\nrisk_per_trade_pct = "0.10"\n',
        '[risk]\nmax_drawdown_pct = "0.75"\n',
        '[risk]\nmax_total_deployed_pct = "0.96"\nmin_cash_buffer_pct = "0.05"\n',
        "[strategy]\nema_fast_period = 200\nema_slow_period = 50\n",
        "[strategy]\nwarmup_bars = 200\nema_slow_period = 200\n",
        "[execution]\norder_ttl_seconds = 5\norder_poll_interval_seconds = 10\n",
        '[exchange]\nuniverse = ["BTCUSDT"]\n',
        '[exchange]\nuniverse = ["BTC/USDT", "btc/usdt"]\n',
        "[exchange]\nuniverse = []\n",
    ],
)
def test_invalid_config_bounds_fail(tmp_path: Path, toml_body: str) -> None:
    cfg_path = tmp_path / "invalid.toml"
    cfg_path.write_text(toml_body, encoding="utf-8")

    with pytest.raises(ValidationError):
        load_config(cfg_path, base_path=Path("config/base.toml"))


def test_load_secrets_env_precedence_and_masking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "# comment line",
                'BYBIT_API_KEY="file-key"',
                "BYBIT_API_SECRET='file-secret'",
                "BYBIT_TESTNET=true",
                "TELEGRAM_BOT_TOKEN=tg-token",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("BYBIT_API_KEY", "env-override-key")
    monkeypatch.delenv("BYBIT_API_SECRET", raising=False)
    monkeypatch.delenv("BYBIT_TESTNET", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)

    secrets = load_secrets(env_file=env_file)
    assert secrets.bybit_api_key is not None
    assert secrets.bybit_api_key.get_secret_value() == "env-override-key"
    assert secrets.bybit_api_secret is not None
    assert secrets.bybit_api_secret.get_secret_value() == "file-secret"
    assert secrets.bybit_testnet is True
    assert secrets.telegram_bot_token is not None
    assert secrets.telegram_bot_token.get_secret_value() == "tg-token"
    assert "file-secret" not in repr(secrets)
    assert "env-override-key" not in repr(secrets)


def test_load_secrets_invalid_bool_raises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BYBIT_TESTNET", "maybe")
    with pytest.raises(ValueError, match="BYBIT_TESTNET"):
        load_secrets(env_file=tmp_path / "missing.env")
