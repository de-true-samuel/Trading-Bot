#!/usr/bin/env bash
# Daily hot-backup + AES-256 encryption + optional off-host upload for TradingBot SQLite state.
# Safe to run alongside WAL-mode live/shadow daemon via `sqlite3 ... ".backup ..."`.

set -euo pipefail

DB_PATH="${DB_PATH:-/opt/tradingbot/runs/live.sqlite}"
BACKUP_DIR="${BACKUP_DIR:-/opt/tradingbot/backups}"
RETENTION_DAYS="${RETENTION_DAYS:-30}"
PASSPHRASE_FILE="${BACKUP_PASSPHRASE_FILE:-/etc/tradingbot/backup.key}"
OFFHOST_REMOTE="${OFFHOST_REMOTE:-}" # e.g., rclone target "s3-backups:tradingbot-sqlite/"

if [[ ! -f "$DB_PATH" ]]; then
  echo "ERROR: SQLite database not found at $DB_PATH" >&2
  exit 1
fi

if [[ ! -r "$PASSPHRASE_FILE" ]]; then
  echo "ERROR: Backup encryption passphrase file not readable at $PASSPHRASE_FILE" >&2
  exit 1
fi

umask 077
mkdir -p "$BACKUP_DIR"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BASE_NAME="$(basename "$DB_PATH" .sqlite)"
TMP_SNAP="$(mktemp "${BACKUP_DIR}/${BASE_NAME}_${STAMP}.sqlite.XXXXXX")"
FINAL_ENC="${BACKUP_DIR}/${BASE_NAME}_${STAMP}.sqlite.gz.gpg"

cleanup() {
  rm -f "$TMP_SNAP" "${TMP_SNAP}.gz"
}
trap cleanup EXIT

# 1. Online hot snapshot (consistent under WAL mode)
sqlite3 "$DB_PATH" ".timeout 10000" ".backup '$TMP_SNAP'"

# 2. Verify SQLite integrity before encrypting
INTEGRITY="$(sqlite3 "$TMP_SNAP" "PRAGMA integrity_check;")"
if [[ "$INTEGRITY" != "ok" ]]; then
  echo "ERROR: Backup integrity_check failed: $INTEGRITY" >&2
  exit 2
fi

# 3. Compress + symmetric AES-256 GPG encryption
gzip -9 -c "$TMP_SNAP" > "${TMP_SNAP}.gz"
gpg --batch --yes --pinentry-mode loopback \
  --passphrase-file "$PASSPHRASE_FILE" \
  --symmetric --cipher-algo AES256 \
  --output "$FINAL_ENC" \
  "${TMP_SNAP}.gz"

sha256sum "$FINAL_ENC" > "${FINAL_ENC}.sha256"
echo "LOCAL BACKUP OK: $FINAL_ENC"

# 4. Optional off-host upload (rclone / scp configured by operator)
if [[ -n "$OFFHOST_REMOTE" ]]; then
  if command -v rclone >/dev/null 2>&1; then
    rclone copy "$FINAL_ENC" "$OFFHOST_REMOTE"
    rclone copy "${FINAL_ENC}.sha256" "$OFFHOST_REMOTE"
    echo "OFFHOST UPLOAD OK: $OFFHOST_REMOTE"
  else
    echo "WARNING: OFFHOST_REMOTE set ($OFFHOST_REMOTE) but rclone is not installed" >&2
    exit 3
  fi
fi

# 5. Prune expired local backups
find "$BACKUP_DIR" -maxdepth 1 -name "${BASE_NAME}_*.sqlite.gz.gpg*" -mtime "+${RETENTION_DAYS}" -delete
