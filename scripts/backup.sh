#!/usr/bin/env bash
# Encrypted, off-VPS backup for the Solana dip-bot.
#
# Backs up state + config (NEVER the private key unless you explicitly opt in),
# encrypts the archive, and ships it to an off-VPS destination.
#
# Config (env or /etc/dipbot/backup.env):
#   BACKUP_DIR         local staging dir            (default: <repo>/backups)
#   BACKUP_DEST        rclone remote or scp target  (e.g. b2:dipbot-backups | user@host:/srv/bk)
#   BACKUP_PASSPHRASE  encryption passphrase        (REQUIRED)
#   BACKUP_INCLUDE_KEY "true" to also back up the keyfile (default: false)
#   DIPBOT_DIR         bot install dir              (default: script's parent)
#   BACKUP_KEEP        how many local archives to keep (default: 14)
#
# Usage:  ./scripts/backup.sh
# Exit codes: 0 ok, 1 config error, 2 backup/encrypt error, 3 upload error.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIPBOT_DIR="${DIPBOT_DIR:-$(dirname "$SCRIPT_DIR")}"
BACKUP_DIR="${BACKUP_DIR:-$DIPBOT_DIR/backups}"
BACKUP_KEEP="${BACKUP_KEEP:-14}"
BACKUP_INCLUDE_KEY="${BACKUP_INCLUDE_KEY:-false}"

# Optional env file
[ -f /etc/dipbot/backup.env ] && . /etc/dipbot/backup.env

log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"; }
die() { log "ERROR: $*"; exit "${2:-1}"; }

[ -n "${BACKUP_PASSPHRASE:-}" ] || die "BACKUP_PASSPHRASE is not set" 1
[ -n "${BACKUP_DEST:-}" ] || die "BACKUP_DEST is not set" 1

mkdir -p "$BACKUP_DIR"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
HOST="$(hostname -s 2>/dev/null || echo host)"
ARCHIVE="$BACKUP_DIR/dipbot-$HOST-$STAMP.tar.gz"
ENC="$ARCHIVE.enc"

# ---- what to back up (state + config; secrets excluded by default) ----
INCLUDE=()
for p in data config.json .env.example; do
  [ -e "$DIPBOT_DIR/$p" ] && INCLUDE+=("$p")
done
if [ "$BACKUP_INCLUDE_KEY" = "true" ]; then
  for p in keypair.json wallet.json id.json; do
    [ -e "$DIPBOT_DIR/$p" ] && INCLUDE+=("$p")
  done
  log "WARNING: BACKUP_INCLUDE_KEY=true — the private key WILL be in this archive"
fi
[ "${#INCLUDE[@]}" -gt 0 ] || die "nothing to back up under $DIPBOT_DIR" 2

log "creating archive of: ${INCLUDE[*]}"
tar -czf "$ARCHIVE" -C "$DIPBOT_DIR" "${INCLUDE[@]}" || die "tar failed" 2

# ---- encrypt (age preferred, gpg fallback) ----
if command -v age >/dev/null 2>&1; then
  printf '%s' "$BACKUP_PASSPHRASE" | age -p -a -o "$ENC" "$ARCHIVE" \
    || die "age encryption failed" 2
elif command -v gpg >/dev/null 2>&1; then
  gpg --batch --yes --symmetric --cipher-algo AES256 \
      --passphrase-fd 3 -o "$ENC" "$ARCHIVE" 3<<<"$BACKUP_PASSPHRASE" \
    || die "gpg encryption failed" 2
else
  die "neither 'age' nor 'gpg' is installed" 2
fi
shred -u "$ARCHIVE" 2>/dev/null || rm -f "$ARCHIVE"
log "encrypted -> $ENC ($(du -h "$ENC" | cut -f1))"

# ---- ship off-VPS ----
if [[ "$BACKUP_DEST" == *:* && "$BACKUP_DEST" != /* ]]; then
  if command -v rclone >/dev/null 2>&1 && [[ "$BACKUP_DEST" != *@* ]]; then
    rclone copy "$ENC" "$BACKUP_DEST" || die "rclone upload failed" 3
  else
    scp -q "$ENC" "$BACKUP_DEST" || die "scp upload failed" 3
  fi
else
  mkdir -p "$BACKUP_DEST" && cp "$ENC" "$BACKUP_DEST/" || die "local copy failed" 3
fi
log "shipped to $BACKUP_DEST"

# ---- prune local archives ----
ls -1t "$BACKUP_DIR"/dipbot-*.tar.gz.enc 2>/dev/null | tail -n +$((BACKUP_KEEP + 1)) | xargs -r rm -f
log "done"
