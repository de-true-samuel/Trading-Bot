# TradingBot Operational Runbooks

These procedures govern day-2 operations, incident response, and safe upgrades for Shadow and Live instances running the 4h bar-aligned daemon (`00:00`, `04:00`, `08:00`, `12:00`, `16:00`, `20:00 UTC`).

> [!IMPORTANT]
> Never run manual ad-hoc trades inside the bot's dedicated Bybit Spot subaccount, and never clear `reconciliation_halted` or `kill_switch_active` without confirming that SQLite balances/orders match Bybit 1:1.

---

## 1. Routine Health & Pre-Flight Checks

### Verify Service, NTP Drift, and State
```bash
# systemd service status & recent structured logs
systemctl status tradingbot --no-pager
journalctl -u tradingbot -n 50 --no-pager

# Confirm NTP synchronization and drift < 500ms
chronyc tracking          # or: timedatectl status

# Inspect local SQLite portfolio, active orders, and halt flags
uv run bot status --config config/live.toml
```

### Run Pre-Flight & Daily Ledger Audit
```bash
uv run bot preflight --config config/live.toml
uv run bot export-ledger --config config/live.toml --out runs/ledger_$(date -u +%Y%m%d).csv
```

During **Shadow Burn-In (Phase 7)**, run parity verification after syncing the latest closed `4h` candles:
```bash
uv run bot parity-check --config config/shadow.toml --source binance --sync-first --out runs/parity_latest
```

---

## 2. Emergency Flatten & API Key Revoke

Use when an incident requires immediate liquidation of all open Spot positions and full trading revocation (compromised host/key, runaway behavior, exchange anomaly, or manual emergency exit).

1. **Stop the daemon** so no new bar-close cycle submits orders while liquidating:
   ```bash
   sudo systemctl stop tradingbot
   ```
   Wait until `systemctl is-active tradingbot` returns `inactive` (check `runs/live.lock` is released).

2. **Cancel open orders (including exchange hard stops) and market-flatten non-dust positions:**
   ```bash
   cd /opt/tradingbot
   uv run bot flatten --config config/live.toml --confirm
   ```
   `flatten` cancels all active exchange orders, sells non-dust Base holdings via emergency market orders, sets `kill_switch_active = "true"` in `system_flags`, and persists the updated state to SQLite.

3. **Verify zero open orders and zero non-dust exposure:**
   ```bash
   uv run bot status --config config/live.toml
   uv run bot reconcile --config config/live.toml
   ```

4. **Revoke API Key in Bybit:**
   - Log into the Bybit main/subaccount dashboard **API Management**.
   - Delete / disable the bot's Spot API key immediately.
   - Visually confirm **0 Open Orders** and **0 non-dust Spot balances** remain in the dedicated subaccount.

---

## 3. Reconciliation Mismatch Recovery

The daemon automatically sets `reconciliation_halted = "true"` in `system_flags` and skips new entries whenever startup or periodic reconciliation detects unresolved drift between SQLite (`orders`, `fills`, `positions`) and Bybit Spot balances/open orders (e.g., manual trade in subaccount, external cancellation, or `UNKNOWN_NEEDS_RECONCILE` order).

1. **Inspect current state & mismatches:**
   ```bash
   uv run bot status --config config/live.toml
   uv run bot reconcile --config config/live.toml
   ```
   Review `logs/live.jsonl` (`reconciliation_mismatch` / `unknown_order_reconcile`) and compare against Bybit Spot Order History & Asset Balances.

2. **Snapshot the database before touching any rows:**
   ```bash
   sqlite3 /opt/tradingbot/runs/live.sqlite ".backup '/opt/tradingbot/runs/live.pre_repair.sqlite'"
   ```

3. **Resolve the root cause on Bybit / SQLite:**
   - If Bybit filled or canceled an `UNKNOWN_NEEDS_RECONCILE` order and `bot reconcile` reports `RECONCILE CLEAN`, no manual DB edit is needed.
   - If you made an accidental manual transfer/trade in the subaccount, unwind it on Bybit (or adjust subaccount balances back to expected state) until `uv run bot reconcile --config config/live.toml` reports `RECONCILE CLEAN`.

4. **Clear the halt flag only after `RECONCILE CLEAN`:**
   ```bash
   sqlite3 /opt/tradingbot/runs/live.sqlite \
     "UPDATE system_flags SET value='false', updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='reconciliation_halted';"
   sudo systemctl restart tradingbot
   ```

---

## 4. Kill-Switch & Consecutive-Rejection Reset

Triggered automatically when portfolio drawdown exceeds `risk.max_drawdown_pct` (`15%` default) or `consecutive_rejections >= risk.max_consecutive_rejections` (`5` default). When `kill_switch_active = "true"`, the daemon liquidates positions and stays halted across restarts.

1. **Investigate root cause first** in `logs/live.jsonl`, `bot status`, and `bot export-ledger`. Do **not** re-arm until market/API/config health is verified.
2. **Confirm Bybit Spot subaccount is clean** via `uv run bot reconcile --config config/live.toml`.
3. **Optionally sync `equity_hwm` / reset halt flags** only after operator sign-off:
   ```bash
   sqlite3 /opt/tradingbot/runs/live.sqlite \
     "UPDATE system_flags SET value='false', updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='kill_switch_active';"
   sqlite3 /opt/tradingbot/runs/live.sqlite \
     "UPDATE system_flags SET value='0', updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='consecutive_rejections';"
   ```
   *(If resetting after a real 15% drawdown, confirm you understand the new `equity_hwm` vs current equity or intentionally re-baseline capital in a fresh DB / adjusted config.)*
4. **Verify pre-flight and restart service:**
   ```bash
   uv run bot preflight --config config/live.toml
   sudo systemctl restart tradingbot
   ```

---

## 5. API Key Rotation

Perform every 60–90 days between `4h` bar closes (e.g., at `HH:15 UTC` to `HH:45 UTC`):

1. Confirm next `4h` boundary is at least 20 minutes away and check `uv run bot status --config config/live.toml`.
2. In Bybit **API Management**, create the new subaccount API key with:
   - Permissions: **Spot Trade + Read ONLY** (Withdrawals & Transfers **disabled**).
   - IP Whitelist: VPS static public IP(s) only.
3. Stop the daemon cleanly: `sudo systemctl stop tradingbot`.
4. Update `BYBIT_API_KEY` and `BYBIT_API_SECRET` in `/opt/tradingbot/.env` (`chmod 600 /opt/tradingbot/.env`).
5. Validate authentication and reconciliation before starting:
   ```bash
   uv run bot preflight --config config/live.toml
   uv run bot reconcile --config config/live.toml
   ```
6. Start the daemon and confirm clean startup logs:
   ```bash
   sudo systemctl start tradingbot
   journalctl -u tradingbot -n 30 --no-pager
   ```
7. Delete the old API key in Bybit once the first post-rotation heartbeat/bar cycle succeeds.

---

## 6. Between-Bar Code / Config Upgrades

Always upgrade between closed `4h` candle boundaries (`XX:05`–`XX:50 UTC`, never within 5 minutes of `00:00/04:00/08:00/12:00/16:00/20:00 UTC`).

1. Run an on-demand hot backup:
   ```bash
   sudo systemctl start tradingbot-backup.service
   ```
2. Stop the daemon cleanly (waits up to `30s` for in-flight cycle):
   ```bash
   sudo systemctl stop tradingbot
   ```
3. Pull release & sync locked dependencies:
   ```bash
   cd /opt/tradingbot
   git fetch --all && git checkout <release-tag-or-commit>
   uv sync --frozen --no-dev
   ```
4. Run config validation, tests (if dev env) and preflight:
   ```bash
   uv run bot config-check --config config/live.toml
   uv run bot preflight --config config/live.toml
   ```
5. Start the service and monitor:
   ```bash
   sudo systemctl start tradingbot
   journalctl -u tradingbot -f
   ```

---

## 7. Backup & Restore Drill (Quarterly / Pre-Live Gate)

`deploy/tradingbot-backup.timer` runs `deploy/backup_sqlite.sh` daily at `02:15 UTC`. Test recovery on a separate directory (never overwriting an active DB):

```bash
mkdir -p /tmp/tb_restore_test
sha256sum -c /opt/tradingbot/backups/live_<STAMP>.sqlite.gz.gpg.sha256
gpg --batch --yes --pinentry-mode loopback \
  --passphrase-file /etc/tradingbot/backup.key \
  --decrypt /opt/tradingbot/backups/live_<STAMP>.sqlite.gz.gpg \
  | gunzip -c > /tmp/tb_restore_test/restored.sqlite

sqlite3 /tmp/tb_restore_test/restored.sqlite "PRAGMA integrity_check;"
# Expect: ok

rm -rf /tmp/tb_restore_test
```

To recover an actual damaged production DB, stop `tradingbot`, restore into `/opt/tradingbot/runs/live.sqlite`, run `uv run bot reconcile --config config/live.toml`, then `sudo systemctl start tradingbot`.
