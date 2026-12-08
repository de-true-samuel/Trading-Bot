"""Real-time notification delivery (Telegram, Discord, heartbeat webhook)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

import httpx
import structlog

from bot.config import RuntimeSecrets

_logger = structlog.get_logger(__name__)


class AlertSeverity(StrEnum):
    """Alert severity levels."""

    INFO = "INFO"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"


class NotifierPort(Protocol):
    """Notification delivery interface."""

    def notify(
        self,
        severity: AlertSeverity,
        title: str,
        message: str,
        *,
        context: Mapping[str, str] | None = None,
    ) -> None:
        """Send an operational alert (must never raise to caller)."""
        ...

    def ping_heartbeat(self) -> None:
        """Ping external dead-man's-switch URL if configured (must never raise)."""
        ...


@dataclass(frozen=True, slots=True)
class RecordedAlert:
    """Captured alert record for testing and chaos drills."""

    severity: AlertSeverity
    title: str
    message: str
    context: dict[str, str]


class RecordingNotifier:
    """In-memory NotifierPort useful for tests and shadow/backtest diagnostics."""

    def __init__(self) -> None:
        self.alerts: list[RecordedAlert] = []
        self.heartbeat_pings: int = 0

    def notify(
        self,
        severity: AlertSeverity,
        title: str,
        message: str,
        *,
        context: Mapping[str, str] | None = None,
    ) -> None:
        """Record alert locally."""
        self.alerts.append(
            RecordedAlert(
                severity=severity,
                title=title,
                message=message,
                context=dict(context) if context is not None else {},
            )
        )

    def ping_heartbeat(self) -> None:
        """Increment heartbeat counter."""
        self.heartbeat_pings += 1


class HttpNotifier:
    """Timeout-bounded HTTP notifier supporting Telegram, Discord, and heartbeat pings."""

    def __init__(
        self,
        secrets: RuntimeSecrets,
        *,
        timeout_seconds: float = 5.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._secrets = secrets
        self._timeout = timeout_seconds
        self._owns_client = client is None
        self._client = client if client is not None else httpx.Client(timeout=timeout_seconds)

    def close(self) -> None:
        """Close underlying httpx client if owned."""
        if self._owns_client:
            self._client.close()

    def notify(
        self,
        severity: AlertSeverity,
        title: str,
        message: str,
        *,
        context: Mapping[str, str] | None = None,
    ) -> None:
        """Deliver alert via Telegram and/or Discord without propagating network errors."""
        ctx_str = (
            " | " + ", ".join(f"{k}={v}" for k, v in sorted(context.items())) if context else ""
        )
        formatted = f"[{severity.value}] {title}: {message}{ctx_str}"

        if self._secrets.telegram_bot_token is not None and self._secrets.telegram_chat_id:
            token = self._secrets.telegram_bot_token.get_secret_value()
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            try:
                resp = self._client.post(
                    url,
                    json={"chat_id": self._secrets.telegram_chat_id, "text": formatted},
                )
                resp.raise_for_status()
            except Exception as exc:
                _logger.warning("telegram_alert_failed", error=str(exc), title=title)

        if self._secrets.discord_webhook_url is not None:
            url = self._secrets.discord_webhook_url.get_secret_value()
            try:
                resp = self._client.post(url, json={"content": formatted})
                resp.raise_for_status()
            except Exception as exc:
                _logger.warning("discord_alert_failed", error=str(exc), title=title)

    def ping_heartbeat(self) -> None:
        """Send dead-man's-switch GET ping if HEARTBEAT_PING_URL is configured."""
        if self._secrets.heartbeat_ping_url is None:
            return
        url = self._secrets.heartbeat_ping_url.get_secret_value()
        try:
            resp = self._client.get(url)
            resp.raise_for_status()
        except Exception as exc:
            _logger.warning("heartbeat_ping_failed", error=str(exc))
