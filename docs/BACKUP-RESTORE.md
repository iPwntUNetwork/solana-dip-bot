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

## Setup

1. Install an encryptor: `age` (preferred) or `gpg`.
2. Install `rclone` (for cloud) or configure SSH keys (for `scp`).
3. Create `/etc/dipbot/backup.env` (chmod 600):

   ```sh
   BACKUP_PASSPHRASE='<long-random-passphrase>'   # store in your password manager
   BACKUP_DEST='b2:dipbot-backups'                # rclone remote, or user@host:/srv/bk
   BACKUP_DIR='/opt/dipbot/backups'
   BACKUP_KEEP=14
   # BACKUP_INCLUDE_KEY=false
   ```

4. Test once: `./scripts/backup.sh` → confirm the `.enc` file appears at the destination.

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
2. **Fetch the latest archive** from the off-VPS destination:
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
| Passphrase lost | restore drill fails | **unrecoverable** — rotate to a new passphrase and re-back-up |
| VPS lost | — | restore on a fresh host, re-provision `.env`, re-arm |
| Key lost | wallet unreachable | restore key from its **separate** offline backup |
