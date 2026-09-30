#!/usr/bin/env bash
# Restore a dip-bot backup produced by scripts/backup.sh.
#
# Usage:
#   ./scripts/restore.sh <archive.tar.gz.enc> [target_dir]
#
# Env:
#   BACKUP_PASSPHRASE  decryption passphrase (REQUIRED)
#   DIPBOT_DIR         default target dir (default: script's parent)
#
# SAFETY: refuses to overwrite a running bot's data unless FORCE=1.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIPBOT_DIR="${DIPBOT_DIR:-$(dirname "$SCRIPT_DIR")}"
ENC="${1:-}"
TARGET="${2:-$DIPBOT_DIR}"

log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"; }
die() { log "ERROR: $*"; exit 1; }

[ -n "$ENC" ] || die "usage: restore.sh <archive.tar.gz.enc> [target_dir]"
[ -f "$ENC" ] || die "archive not found: $ENC"
[ -n "${BACKUP_PASSPHRASE:-}" ] || die "BACKUP_PASSPHRASE is not set"

if pgrep -f "app.py" >/dev/null 2>&1 && [ "${FORCE:-0}" != "1" ]; then
  die "bot appears to be running — stop it first (systemctl stop dipbot) or set FORCE=1"
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
OUT="$TMP/restore.tar.gz"

log "decrypting $ENC"
if command -v age >/dev/null 2>&1 && head -c 64 "$ENC" | grep -q "BEGIN AGE"; then
  printf '%s' "$BACKUP_PASSPHRASE" | age -d -o "$OUT" "$ENC" || die "age decrypt failed"
else
  gpg --batch --yes --decrypt --passphrase-fd 3 -o "$OUT" "$ENC" 3<<<"$BACKUP_PASSPHRASE" \
    || die "gpg decrypt failed"
fi

log "extracting into $TARGET"
mkdir -p "$TARGET"
tar -xzf "$OUT" -C "$TARGET" || die "extract failed"

log "restored. Next steps:"
log "  1) verify data/ and config.json look right"
log "  2) ensure .env (secrets) is present — it is NOT in the backup by default"
log "  3) systemctl start dipbot && curl -s localhost:\$PORT/healthz"
log "done"
