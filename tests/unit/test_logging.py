from __future__ import annotations

import json
import logging
from pathlib import Path

import structlog
from pydantic import SecretStr

from bot.logging import REDACTED, configure_logging, redact_secrets


def test_redact_secrets_masks_nested_fields() -> None:
    payload = {
        "symbol": "BTC/USDT",
        "api_key": "abc123",
        "nested": {
            "apiSecret": "xyz",
            "webhook_url": "https://discord.com/api/webhooks/123",
            "safe": 42,
        },
        "items": [{"token": "tok"}, {"qty": "0.5"}],
        "secret_obj": SecretStr("top-secret"),
    }

    cleaned = redact_secrets(None, "info", payload)
    assert cleaned["symbol"] == "BTC/USDT"
    assert cleaned["api_key"] == REDACTED
    assert cleaned["nested"]["apiSecret"] == REDACTED
    assert cleaned["nested"]["webhook_url"] == REDACTED
    assert cleaned["nested"]["safe"] == 42
    assert cleaned["items"][0]["token"] == REDACTED
    assert cleaned["items"][1]["qty"] == "0.5"
    assert cleaned["secret_obj"] == REDACTED


def test_configure_logging_writes_utc_json_lines(tmp_path: Path) -> None:
    log_path = tmp_path / "logs" / "bot.jsonl"
    configure_logging(level="INFO", log_json=True, log_file=log_path, retention_days=7)
    try:
        logger = structlog.get_logger("test.logger")
        logger.info("order_test", symbol="BTC/USDT", api_key="do-not-leak")
    finally:
        root = logging.getLogger()
        for handler in list(root.handlers):
            handler.close()
            root.removeHandler(handler)

    lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["event"] == "order_test"
    assert record["symbol"] == "BTC/USDT"
    assert record["api_key"] == REDACTED
    assert record["timestamp"].endswith("Z") or record["timestamp"].endswith("+00:00")
