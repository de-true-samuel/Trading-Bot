"""Tests validating Phase 8 deployment units, backup script, README, and runbooks."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from bot.storage import SqliteStateRepository

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_systemd_units_and_backup_timer_hardening() -> None:
    live_unit = (_REPO_ROOT / "deploy" / "tradingbot.service").read_text(encoding="utf-8")
    shadow_unit = (_REPO_ROOT / "deploy" / "tradingbot-shadow.service").read_text(encoding="utf-8")
    backup_unit = (_REPO_ROOT / "deploy" / "tradingbot-backup.service").read_text(encoding="utf-8")
    backup_timer = (_REPO_ROOT / "deploy" / "tradingbot-backup.timer").read_text(encoding="utf-8")

    for unit_text in (live_unit, shadow_unit):
        assert "Restart=on-failure" in unit_text
        assert "RestartSec=10" in unit_text
        assert "User=tradingbot" in unit_text
        assert "NoNewPrivileges=true" in unit_text
        assert "bot config-check" in unit_text

    assert "bot run --mode live --config /opt/tradingbot/config/live.toml" in live_unit
    assert "bot run --mode shadow --config /opt/tradingbot/config/shadow.toml" in shadow_unit
    assert "ExecStart=/opt/tradingbot/deploy/backup_sqlite.sh" in backup_unit
    assert "OnCalendar=" in backup_timer


def test_backup_script_uses_online_backup_integrity_check_and_aes256() -> None:
    script = (_REPO_ROOT / "deploy" / "backup_sqlite.sh").read_text(encoding="utf-8")
    assert ".backup" in script
    assert "PRAGMA integrity_check;" in script
    assert "--cipher-algo AES256" in script
    assert "sha256sum" in script


def test_readme_runbooks_and_env_example_present() -> None:
    readme = (_REPO_ROOT / "README.md").read_text(encoding="utf-8")
    runbooks = (_REPO_ROOT / "docs" / "RUNBOOKS.md").read_text(encoding="utf-8")
    env_example = (_REPO_ROOT / ".env.example").read_text(encoding="utf-8")

    assert "bot parity-check" in readme
    assert "bot preflight" in readme
    for heading in (
        "Emergency Flatten",
        "Reconciliation Mismatch Recovery",
        "Kill-Switch",
        "API Key Rotation",
        "Between-Bar",
        "Backup & Restore",
    ):
        assert heading in runbooks

    for key in ("BYBIT_API_KEY=", "BYBIT_API_SECRET=", "TELEGRAM_BOT_TOKEN="):
        assert key in env_example


def test_sqlite_online_backup_preserves_state_and_passes_integrity_check(tmp_path: Path) -> None:
    src_db = tmp_path / "live.sqlite"
    bak_db = tmp_path / "live.backup.sqlite"

    repo = SqliteStateRepository(src_db)
    try:
        repo.set_flag("kill_switch_active", "false")
        src_conn = sqlite3.connect(src_db)
        dst_conn = sqlite3.connect(bak_db)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
    finally:
        repo.close()

    check_conn = sqlite3.connect(bak_db)
    try:
        integrity = check_conn.execute("PRAGMA integrity_check;").fetchone()[0]
        flag_val = check_conn.execute(
            "SELECT value FROM system_flags WHERE key = ?",
            ("kill_switch_active",),
        ).fetchone()[0]
    finally:
        check_conn.close()

    assert integrity == "ok"
    assert flag_val == "false"
