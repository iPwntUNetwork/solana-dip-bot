#!/usr/bin/env bash
# Encrypted, off-VPS backup for the Solana dip-bot.
#
# Backs up state + config (NEVER the private key unless you explicitly opt in),
# encrypts the archive, and ships it to an off-VPS destination.
#
# Destinations (BACKUP_DEST):
#   s3://<bucket>[/<prefix>]   Cloudflare R2 / any S3-compatible store
#                              (uses aws-cli; falls back to rclone if present)
#   <remote>:<path>            rclone remote (e.g. r2:dipbot-backups | b2:dipbot-backups)
#   user@host:/path            scp target
#   /abs/path or rel/path      local directory copy (NOT off-VPS -- same box)
#
# Config (env or /etc/dipbot/backup.env):
#   BACKUP_DEST        destination (see above)                     (REQUIRED)
#   BACKUP_PASSPHRASE  encryption passphrase                       (REQUIRED)
#   BACKUP_DIR         local staging dir            (default: <repo>/backups)
#   BACKUP_INCLUDE_KEY "true" to also back up the keyfile   (default: false)
#   DIPBOT_DIR         bot install dir              (default: script's parent)
#   BACKUP_KEEP        how many local archives to keep      (default: 14)
#   BACKUP_SKIP_VERIFY "true" to skip the post-upload check  (default: false)
#
# Cloudflare R2 / S3 only (used when BACKUP_DEST starts with s3://):
#   BACKUP_S3_ENDPOINT           https://<account_id>.r2.cloudflarestorage.com
#   BACKUP_S3_ACCESS_KEY_ID      R2 API token Access Key ID
#   BACKUP_S3_SECRET_ACCESS_KEY  R2 API token Secret Access Key
#   BACKUP_S3_REGION             default: auto  (R2 always uses "auto")
#
# Setup guide: docs/R2-BACKUP-SETUP.md  ·  Runbook: docs/BACKUP-RESTORE.md
#
# Usage:  ./scripts/backup.sh
# Exit codes: 0 ok, 1 config error, 2 backup/encrypt error, 3 upload/verify error.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIPBOT_DIR="${DIPBOT_DIR:-$(dirname "$SCRIPT_DIR")}"
BACKUP_DIR="${BACKUP_DIR:-$DIPBOT_DIR/backups}"
BACKUP_KEEP="${BACKUP_KEEP:-14}"
BACKUP_INCLUDE_KEY="${BACKUP_INCLUDE_KEY:-false}"
BACKUP_SKIP_VERIFY="${BACKUP_SKIP_VERIFY:-false}"
PY="${PYTHON:-python3}"

# Optional env file
[ -f /etc/dipbot/backup.env ] && . /etc/dipbot/backup.env

log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"; }
die() { log "ERROR: $*"; exit "${2:-1}"; }

[ -n "${BACKUP_PASSPHRASE:-}" ] || die "BACKUP_PASSPHRASE is not set" 1
[ -n "${BACKUP_DEST:-}" ] || die "BACKUP_DEST is not set" 1

# Single source of truth for destination parsing (shared with the unit tests).
DEST_KIND="$("$PY" "$SCRIPT_DIR/backup_dest.py" classify "$BACKUP_DEST" 2>/dev/null)" \
  || die "invalid BACKUP_DEST: $BACKUP_DEST" 1

mkdir -p "$BACKUP_DIR"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
HOST="$(hostname -s 2>/dev/null || echo host)"
ARCHIVE="$BACKUP_DIR/dipbot-$HOST-$STAMP.tar.gz"
ENC="$ARCHIVE.enc"
ENC_NAME="$(basename "$ENC")"

# ---- what to back up (state + config; secrets excluded by default) ----
INCLUDE=()
for p in data config.json .env.example; do
  [ -e "$DIPBOT_DIR/$p" ] && INCLUDE+=("$p")
done
if [ "$BACKUP_INCLUDE_KEY" = "true" ]; then
  for p in keypair.json wallet.json id.json; do
    [ -e "$DIPBOT_DIR/$p" ] && INCLUDE+=("$p")
  done
  log "WARNING: BACKUP_INCLUDE_KEY=true -- the private key WILL be in this archive"
fi
[ "${#INCLUDE[@]}" -gt 0 ] || die "nothing to back up under $DIPBOT_DIR" 2

log "creating archive of: ${INCLUDE[*]}"
tar -czf "$ARCHIVE" -C "$DIPBOT_DIR" "${INCLUDE[@]}" || die "tar failed" 2

# ---- encrypt (gpg preferred: headless-safe; age fallback) ----
# NOTE: `age -p` needs a TTY to read the passphrase and fails under systemd
# ("standard input is not a terminal, and /dev/tty is not available"), so gpg
# (--passphrase-fd) is preferred for unattended/timer runs.
if command -v gpg >/dev/null 2>&1; then
  gpg --batch --yes --symmetric --cipher-algo AES256 \
      --passphrase-fd 3 -o "$ENC" "$ARCHIVE" 3<<<"$BACKUP_PASSPHRASE" \
    || die "gpg encryption failed" 2
elif command -v age >/dev/null 2>&1; then
  printf '%s' "$BACKUP_PASSPHRASE" | age -p -a -o "$ENC" "$ARCHIVE" \
    || die "age encryption failed" 2
else
  die "neither 'age' nor 'gpg' is installed" 2
fi
shred -u "$ARCHIVE" 2>/dev/null || rm -f "$ARCHIVE"
log "encrypted -> $ENC ($(du -h "$ENC" | cut -f1))"

# ---- ship off-VPS ----
VERIFY_TARGET=""
case "$DEST_KIND" in
  local)
    mkdir -p "$BACKUP_DEST" && cp "$ENC" "$BACKUP_DEST/" || die "local copy failed" 3
    VERIFY_TARGET="$BACKUP_DEST/$ENC_NAME"
    ;;
  rclone)
    command -v rclone >/dev/null 2>&1 || die "rclone is not installed (needed for BACKUP_DEST=$BACKUP_DEST)" 3
    rclone copy "$ENC" "$BACKUP_DEST" || die "rclone upload failed" 3
    VERIFY_TARGET="$BACKUP_DEST/$ENC_NAME"
    ;;
  scp)
    scp -q "$ENC" "$BACKUP_DEST" || die "scp upload failed" 3
    ;;
  s3)
    [ -n "${BACKUP_S3_ENDPOINT:-}" ] || die "BACKUP_S3_ENDPOINT is not set" 1
    [ -n "${BACKUP_S3_ACCESS_KEY_ID:-}" ] || die "BACKUP_S3_ACCESS_KEY_ID is not set" 1
    [ -n "${BACKUP_S3_SECRET_ACCESS_KEY:-}" ] || die "BACKUP_S3_SECRET_ACCESS_KEY is not set" 1
    S3_REGION="${BACKUP_S3_REGION:-auto}"
    S3_TARGET="$("$PY" "$SCRIPT_DIR/backup_dest.py" s3-target "$BACKUP_DEST")" \
      || die "could not parse s3 destination: $BACKUP_DEST" 1
    S3_URI="s3://$S3_TARGET/$ENC_NAME"
    if command -v aws >/dev/null 2>&1; then
      AWS_ACCESS_KEY_ID="$BACKUP_S3_ACCESS_KEY_ID" \
      AWS_SECRET_ACCESS_KEY="$BACKUP_S3_SECRET_ACCESS_KEY" \
      AWS_DEFAULT_REGION="$S3_REGION" \
        aws --endpoint-url "$BACKUP_S3_ENDPOINT" s3 cp "$ENC" "$S3_URI" \
        || die "aws s3 upload failed" 3
    elif command -v rclone >/dev/null 2>&1; then
      # On-the-fly remote: no `rclone config` needed (provider=Cloudflare implies
      # path-style addressing; no_check_bucket is required for bucket-scoped tokens).
      RCLONE_S3=":s3,provider=Cloudflare,access_key_id=$BACKUP_S3_ACCESS_KEY_ID,secret_access_key=$BACKUP_S3_SECRET_ACCESS_KEY,region=$S3_REGION,endpoint=$BACKUP_S3_ENDPOINT,no_check_bucket=true"
      rclone copy "$ENC" "$RCLONE_S3:$S3_TARGET" || die "rclone s3 upload failed" 3
    else
      die "neither aws-cli nor rclone is installed (needed for BACKUP_DEST=$BACKUP_DEST)" 3
    fi
    VERIFY_TARGET="$S3_URI"
    ;;
  *)
    die "unsupported BACKUP_DEST: $BACKUP_DEST" 1
    ;;
esac
log "shipped to $BACKUP_DEST ($ENC_NAME)"

# ---- verify the object actually landed off-VPS ----
if [ "$BACKUP_SKIP_VERIFY" != "true" ] && [ -n "$VERIFY_TARGET" ]; then
  case "$DEST_KIND" in
    local)
      [ -f "$VERIFY_TARGET" ] && log "verified local: $VERIFY_TARGET" \
        || die "verify failed: $VERIFY_TARGET is missing" 3
      ;;
    rclone)
      out="$(rclone lsf "$VERIFY_TARGET" 2>/dev/null || true)"
      [ -n "$out" ] && log "verified remote: $VERIFY_TARGET" \
        || die "verify failed: $VERIFY_TARGET not found remotely" 3
      ;;
    s3)
      if command -v aws >/dev/null 2>&1; then
        out="$(AWS_ACCESS_KEY_ID="$BACKUP_S3_ACCESS_KEY_ID" \
               AWS_SECRET_ACCESS_KEY="$BACKUP_S3_SECRET_ACCESS_KEY" \
               AWS_DEFAULT_REGION="${BACKUP_S3_REGION:-auto}" \
               aws --endpoint-url "$BACKUP_S3_ENDPOINT" s3 ls "$VERIFY_TARGET" 2>/dev/null || true)"
        [ -n "$out" ] && log "verified remote: $VERIFY_TARGET" \
          || die "verify failed: $VERIFY_TARGET not found in bucket" 3
      else
        log "WARNING: aws-cli missing -- skipping remote existence check"
      fi
      ;;
  esac
fi

# ---- prune local archives ----
ls -1t "$BACKUP_DIR"/dipbot-*.tar.gz.enc 2>/dev/null | tail -n +$((BACKUP_KEEP + 1)) | xargs -r rm -f
log "done"
