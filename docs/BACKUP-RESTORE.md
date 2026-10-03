# Backup & Disaster Recovery

The bot's state (`data/`), config (`config.json`) and — critically — the ability
to **recover** them must not live only on the VPS. This document covers the
encrypted off-VPS backup, the schedule, and the restore drill.

> **The private key is NOT backed up by default.** Losing the key means losing
> the wallet; back it up separately (hardware wallet / paper, offline). Set
> `BACKUP_INCLUDE_KEY=true` only if you accept the key being inside the
> encrypted archive.

## What gets backed up

| Item | Included | Notes |
|------|----------|-------|
| `data/` (state, live state, logs) | ✅ | positions, realized PnL, sweep floor |
| `config.json` | ✅ | strategy + live settings |
| `.env.example` | ✅ | documents required env vars |
| `.env` (real secrets) | ❌ | **never** — keep secrets in a password manager |
| keypair / wallet json | ❌ (opt-in) | `BACKUP_INCLUDE_KEY=true` to include |

## Destinations

`BACKUP_DEST` accepts any of:

| Form | Meaning | Off-VPS? |
|------|---------|----------|
| `s3://<bucket>[/<prefix>]` | **Cloudflare R2** / any S3-compatible store (uses `aws-cli`, rclone fallback) | ✅ |
| `<remote>:<path>` | rclone remote, e.g. `b2:dipbot-backups` | ✅ |
| `user@host:/path` | `scp` to a second host | ✅ |
| `/abs/path` | local directory copy | ❌ same box |

**Cloudflare R2 (recommended)** — a full click-by-click walkthrough (bucket, API
token, endpoint, `.env` lines, verification) is in **[R2-BACKUP-SETUP.md](R2-BACKUP-SETUP.md)**.

## Setup

1. Install an encryptor: `age` (preferred) or `gpg`.
2. Install a uploader: `aws-cli` (for `s3://`/R2), `rclone` (for cloud), or configure
   SSH keys (for `scp`).
3. Create `/etc/dipbot/backup.env` (chmod 600). For **Cloudflare R2**:

   ```sh
   BACKUP_PASSPHRASE='<long-random-passphrase>'   # store in your password manager
   BACKUP_DEST='s3://dipbot-backups'
   BACKUP_S3_ENDPOINT='https://<ACCOUNT_ID>.r2.cloudflarestorage.com'
   BACKUP_S3_ACCESS_KEY_ID='<r2-access-key-id>'
   BACKUP_S3_SECRET_ACCESS_KEY='<r2-secret-access-key>'
   BACKUP_S3_REGION='auto'
   BACKUP_DIR='/opt/dipbot/backups'
   BACKUP_KEEP=14
   # BACKUP_INCLUDE_KEY=false
   ```

   ...or for an rclone remote / scp target:

   ```sh
   BACKUP_DEST='b2:dipbot-backups'                # or user@host:/srv/bk
   ```

4. Test once: `./scripts/backup.sh` → it exits 0, logs `shipped to ...` **and**
   `verified remote: ...`, and the `.enc` object is visible in the bucket.

## Schedule (daily, 03:15 UTC)

Install the systemd timer (recommended):

```sh
sudo cp deploy/dipbot-backup.service /etc/systemd/system/
sudo cp deploy/dipbot-backup.timer   /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now dipbot-backup.timer
systemctl list-timers dipbot-backup.timer
```

Or a cron fallback:

```cron
15 3 * * *  cd /opt/dipbot && /opt/dipbot/scripts/backup.sh >> /var/log/dipbot-backup.log 2>&1
```

## Restore procedure (drill this quarterly)

1. **Stop the bot:** `sudo systemctl stop dipbot`
2. **Fetch the latest archive** from the off-VPS destination. For **R2**:

   ```sh
   aws --endpoint-url "$BACKUP_S3_ENDPOINT" s3 cp \
       "s3://dipbot-backups/dipbot-<host>-<stamp>.tar.gz.enc" /tmp/
   ```

   ...or for an rclone remote:
   `rclone copy b2:dipbot-backups/dipbot-<host>-<stamp>.tar.gz.enc /tmp/`
3. **Restore:**
   ```sh
   export BACKUP_PASSPHRASE='<passphrase>'
   ./scripts/restore.sh /tmp/dipbot-<host>-<stamp>.tar.gz.enc /opt/dipbot
   ```
4. **Re-provision secrets** (not in the backup): recreate `.env` from your
   password manager / `.env.example`.
5. **Verify:** `curl -s localhost:$PORT/healthz` → `ok:true`; check
   `data/dip_live_state.json` positions match the chain.
6. **Start:** `sudo systemctl start dipbot` — the bot boots **disarmed**; a human
   must press Arm (by design).

## Verification checklist

- [ ] `./scripts/backup.sh` exits 0 and the `.enc` lands at `BACKUP_DEST`
- [ ] Archive decrypts with the passphrase (restore drill succeeds)
- [ ] Restored `data/` + `config.json` match the source
- [ ] `.env` is **absent** from the archive (`tar -tzf` after decrypt)
- [ ] Timer is enabled and last run succeeded (`systemctl status dipbot-backup`)
- [ ] Passphrase stored in a password manager, not on the VPS

## Failure modes

| Failure | Detection | Response |
|---------|-----------|----------|
| Backup job fails | timer status / alert | check `BACKUP_DEST` creds, disk space |
| R2 upload 403 | `aws s3 cp` error in log | token lacks Object Read & Write, or is scoped to another bucket |
| R2 "bucket not found" | upload/verify error | wrong `BACKUP_S3_ENDPOINT` account id, or bucket name typo |
| Passphrase lost | restore drill fails | **unrecoverable** — rotate to a new passphrase and re-back-up |
| VPS lost | — | restore on a fresh host, re-provision `.env`, re-arm |
| Key lost | wallet unreachable | restore key from its **separate** offline backup |
