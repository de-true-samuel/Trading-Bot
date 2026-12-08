from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from bot.cli import app

runner = CliRunner()


def test_cli_help_lists_subcommands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in (
        "config-check",
        "data",
        "backtest",
        "run",
        "status",
        "reconcile",
        "flatten",
        "export-ledger",
        "preflight",
        "parity-check",
    ):
        assert cmd in result.output


def test_cli_config_check_succeeds() -> None:
    result = runner.invoke(app, ["config-check", "--config", "config/shadow.toml"])
    assert result.exit_code == 0
    assert "OK mode=shadow config_hash=" in result.output


def test_cli_live_requires_api_keys_and_export_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BYBIT_API_KEY", raising=False)
    monkeypatch.delenv("BYBIT_API_SECRET", raising=False)

    cfg_path = tmp_path / "live.toml"
    cfg_path.write_text(
        "\n".join(
            [
                'mode = "live"',
                "[storage]",
                f'db_path = "{(tmp_path / "runs" / "live.sqlite").as_posix()}"',
                f'log_file = "{(tmp_path / "logs" / "live.jsonl").as_posix()}"',
                "[observability]",
                "log_json = false",
            ]
        ),
        encoding="utf-8",
    )
    import logging

    try:
        res = runner.invoke(app, ["run", "--mode", "live", "--config", str(cfg_path)])
    finally:
        root = logging.getLogger()
        for handler in list(root.handlers):
            handler.close()
            root.removeHandler(handler)
    assert res.exit_code == 2
    assert "BYBIT_API_KEY" in res.output

    out_csv = tmp_path / "ledger.csv"
    exp = runner.invoke(
        app,
        ["export-ledger", "--config", str(cfg_path), "--out", str(out_csv)],
    )
    assert exp.exit_code == 0
    assert out_csv.is_file()
    assert "Exported 0 fills" in exp.output


def test_cli_preflight_offline_and_env_example(tmp_path: Path) -> None:
    from bot.config import load_secrets

    secrets = load_secrets(env_file=Path(".env.example"))
    assert secrets.bybit_testnet is False

    cfg_path = tmp_path / "shadow.toml"
    cfg_path.write_text(
        "\n".join(
            [
                'mode = "shadow"',
                "[storage]",
                f'db_path = "{(tmp_path / "runs" / "shadow.sqlite").as_posix()}"',
                f'lock_file = "{(tmp_path / "runs" / "shadow.lock").as_posix()}"',
            ]
        ),
        encoding="utf-8",
    )
    res = runner.invoke(
        app,
        ["preflight", "--config", str(cfg_path), "--source", "binance", "--no-check-network"],
    )
    assert res.exit_code == 0, res.output
    assert "CONFIG OK mode=shadow source=binance" in res.output
    assert "SECRETS OK" in res.output
