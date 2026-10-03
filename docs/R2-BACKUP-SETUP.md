# Cloudflare R2 Backup — Setup Guide (click-by-click)

Wire the dip-bot's encrypted off-VPS backups to **Cloudflare R2** (S3-compatible).

The backup script ships an **encrypted** archive (state + config, never `.env` or the
private key by default) to R2 using the S3 API. R2 has **no egress fees**, so restores
are free.

> Everything below is done by **you** in the Cloudflare dashboard and on your VPS.
> The repo only needs `aws-cli` (or `rclone`) + the env vars — no code changes.
> **Never paste these secrets into chat, a commit, or an issue.**

---

## 1. Create the R2 bucket

1. Log in at <https://dash.cloudflare.com> and pick your account.
2. Left sidebar → **R2** (under *Storage & Databases*). If prompted, complete the
   R2 subscription (the free tier is plenty: 10 GB storage, no egress fees).
3. Click **Create bucket**.
4. **Bucket name:** `dipbot-backups` (must be globally unique-ish and DNS-safe —
   lowercase letters, numbers, hyphens).
5. **Location:** pick the region closest to your VPS (e.g. *Eastern Europe*,
   *Western Europe*, *ENAM*). Any is fine; latency only affects upload time.
6. **Default storage class:** *Standard*.
7. Click **Create bucket**.

> Do **not** enable public access. Backups stay private.

## 2. Create the R2 API token (S3 credentials)

1. In the R2 page, right-hand panel → **Manage R2 API Tokens** (or
   *Account details → Manage R2 API tokens*).
2. Click **Create API token**.
3. **Token name:** `dipbot-backup-write`.
4. **Permissions:** **Object Read & Write**
   (Read is needed so the post-upload verification, and restores, work).
5. **Specify bucket(s):** choose **Apply to specific buckets only** → select
   `dipbot-backups`. *Scoping the token to just this bucket is the whole point —
   it limits the blast radius if the VPS is compromised.*
6. **TTL:** leave **forever** (or set a long expiry and calendar a rotation —
   see `docs/SECRETS-ROTATION.md`).
7. **Client IP Address Filtering:** optional; set it to your VPS's static IP if it
   has one (extra hardening). Leave blank otherwise.
8. Click **Create API Token**.
9. **Copy the credentials now** — the **Secret Access Key is shown only once**:

   | Field | Where it goes |
   |-------|---------------|
   | **Access Key ID** (32 hex chars) | `BACKUP_S3_ACCESS_KEY_ID` |
   | **Secret Access Key** (64 hex chars) | `BACKUP_S3_SECRET_ACCESS_KEY` |
   | `https://<ACCOUNT_ID>.r2.cloudflarestorage.com` | `BACKUP_S3_ENDPOINT` (the **account ID** is the hex string in the URL, also shown top-right of the R2 page) |
   | Region | always `auto` |

## 3. Install the uploader on the VPS

`aws-cli` is the primary path; `rclone` also works (the script falls back to it).

```sh
# Debian/Ubuntu — the script uses `aws s3 cp`, so aws-cli v2 is simplest:
curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip" -o /tmp/awscliv2.zip
sudo apt-get install -y unzip
unzip -q /tmp/awscliv2.zip -d /tmp && sudo /tmp/aws/install
aws --version

# (or) rclone fallback:
# sudo apt-get install -y rclone
```

Also install an encryptor if you have not already: `sudo apt-get install -y age`
(`gpg` is the fallback and usually already present).

## 4. Add the env vars on the VPS

Create/append `/etc/dipbot/backup.env` with **chmod 600** (this file is read by the
systemd unit; `.env` is **not** — keep secrets out of `.env`):

```sh
sudo install -m 600 -o root -g root /dev/null /etc/dipbot/backup.env
sudo tee /etc/dipbot/backup.env >/dev/null <<'EOF'
BACKUP_PASSPHRASE='<paste-a-long-random-passphrase>'
BACKUP_DEST='s3://dipbot-backups'
BACKUP_S3_ENDPOINT='https://<ACCOUNT_ID>.r2.cloudflarestorage.com'
BACKUP_S3_ACCESS_KEY_ID='<paste-access-key-id>'
BACKUP_S3_SECRET_ACCESS_KEY='<paste-secret-access-key>'
BACKUP_S3_REGION='auto'
BACKUP_DIR='/opt/dipbot/backups'
BACKUP_KEEP=14
# BACKUP_INCLUDE_KEY=false
EOF
sudo chmod 600 /etc/dipbot/backup.env
```

> **Backup vs `.env`:** `BACKUP_DEST`/`BACKUP_*` also appear (commented) in
> `.env.example` for reference, but the running config for the *backup job* is
> `/etc/dipbot/backup.env`. The bot itself does not read these.

## 5. Set `BACKUP_PASSPHRASE` safely

**Generate** a long random passphrase (do this on your workstation):

```sh
openssl rand -base64 48
# or:  python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

- **Store it in your password manager** (1Password/Bitwarden/Vaultwarden…), in an
  entry named e.g. *"DipBot R2 backup passphrase"*.
- Put the **same** value in `/etc/dipbot/backup.env` — never in the repo, never in
  `.env`, never in chat.
- ⚠️ **If you lose it, the backups are unrecoverable.** The archives are encrypted
  with it (age/gpg) before they ever leave the VPS.

## 6. Test the upload (verification command)

From the bot install dir:

```sh
cd /opt/dipbot
export $(grep -v '^#' /etc/dipbot/backup.env | xargs)   # or rely on the systemd EnvironmentFile
./scripts/backup.sh ; echo "exit=$?"
```

Expect `exit=0` and lines like:

```
[...] shipped to s3://dipbot-backups (dipbot-<host>-<stamp>.tar.gz.enc)
[...] verified remote: s3://dipbot-backups/dipbot-<host>-<stamp>.tar.gz.enc
```

Confirm **out-of-band** that the object is really in the bucket:

```sh
aws --endpoint-url "$BACKUP_S3_ENDPOINT" \
    s3 ls "s3://dipbot-backups/" --human-readable
# or:  rclone lsl :s3,provider=Cloudflare,endpoint="$BACKUP_S3_ENDPOINT",region=auto,no_check_bucket=true,access_key_id="$BACKUP_S3_ACCESS_KEY_ID",secret_access_key="$BACKUP_S3_SECRET_ACCESS_KEY":dipbot-backups
```

## 7. Enable the daily timer

```sh
sudo cp deploy/dipbot-backup.service /etc/systemd/system/
sudo cp deploy/dipbot-backup.timer   /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now dipbot-backup.timer
systemctl list-timers dipbot-backup.timer          # shows the next 03:15 UTC run
sudo systemctl start dipbot-backup.service         # run one now
journalctl -u dipbot-backup.service -n 30 --no-pager
```

Cron alternative:

```cron
15 3 * * *  cd /opt/dipbot && set -a && . /etc/dipbot/backup.env && set +a && /opt/dipbot/scripts/backup.sh >> /var/log/dipbot-backup.log 2>&1
```

## 8. Restore drill (do this once now, quarterly after)

```sh
# stop the bot first (restore refuses to clobber a running bot unless FORCE=1)
sudo systemctl stop dipbot

# fetch the newest archive
aws --endpoint-url "$BACKUP_S3_ENDPOINT" s3 ls "s3://dipbot-backups/" | sort | tail -1
aws --endpoint-url "$BACKUP_S3_ENDPOINT" s3 cp \
    "s3://dipbot-backups/dipbot-<host>-<stamp>.tar.gz.enc" /tmp/

export BACKUP_PASSPHRASE='<your passphrase>'
./scripts/restore.sh /tmp/dipbot-<host>-<stamp>.tar.gz.enc /tmp/restore-test   # safer: restore into a scratch dir first

# verify contents, then (for real) into the install dir:
# ./scripts/restore.sh /tmp/<archive>.enc /opt/dipbot
```

Verify the drill passed:

```sh
tar -tzf <(age -d -o - -i - /tmp/<archive>.enc 2>/dev/null || gpg -d /tmp/<archive>.enc) 2>/dev/null | head
#   -> should list data/... and config.json
#   -> should NOT contain .env (secrets are never backed up)
```

Finally: re-provision `.env` from your password manager, then
`sudo systemctl start dipbot` and `curl -s localhost:$PORT/healthz` → `ok:true`.
The bot boots **disarmed** — a human must press Arm.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| `An error occurred (403)` on upload | token lacks **Object Read & Write**, or scoped to a different bucket | recreate the token scoped to `dipbot-backups` |
| `NoSuchBucket` / endpoint errors | wrong account ID in the endpoint, or bucket typo | re-copy `https://<ACCOUNT_ID>.r2.cloudflarestorage.com` |
| `Could not connect to the endpoint URL` | outbound 443 blocked on the VPS, or wrong scheme | allow egress 443; endpoint must be `https://` |
| `neither aws-cli nor rclone is installed` | no uploader | install `aws-cli` (step 3) |
| Upload succeeds but `verify failed` | read permission missing on the token | ensure permission is **Object Read & Write** (not Write-only) |
| `BACKUP_PASSPHRASE is not set` | env file not loaded | the timer reads `/etc/dipbot/backup.env` — check it exists and is chmod 600 |

## See also

- `docs/BACKUP-RESTORE.md` — full backup/restore runbook, schedule, failure modes
- `docs/SECRETS-ROTATION.md` — rotating the R2 token and the passphrase
- `docs/GO-LIVE-STATUS.md` — what remains before real funds
