# Secrets Management & Rotation

All secrets live in **environment variables** (loaded from `.env` on the VPS,
which is git-ignored and never committed). The bot reads the private key in
exactly one place (`solana_wallet.load_secret`); it is never logged, never
returned by `status()`, and never written to config/state files.

## Inventory

| Secret | Env var | Where used | Rotation impact |
|--------|---------|-----------|-----------------|
| Solana private key | `SOLANA_PRIVATE_KEY` (or `SOLANA_KEYFILE`) | signing swaps / sweeps | **wallet change** — fund the new wallet, re-arm |
| RPC URL (if keyed) | `SOLANA_RPC_URL` | all RPC calls | restart |
| Jupiter API key | `JUPITER_API_KEY` | swap quotes | restart |
| Panel admin password | `ADMIN_PASSWORD` | dashboard login | restart |
| Session secret | `SECRET_KEY` | cookie signing | **logs everyone out** |
| Alert webhook | `ALERT_WEBHOOK_URL` | watchdog alerts | restart |
| Backup passphrase | `BACKUP_PASSPHRASE` | backup encryption | re-encrypt backups |

## Rotation cadence

- **RPC / Jupiter keys:** every 90 days, or immediately on suspected leak.
- **Panel password:** every 90 days.
- **Session secret:** every 90 days (or on any suspected session compromise).
- **Backup passphrase:** yearly, or on operator change.
- **Wallet key:** only on compromise — it is the wallet identity.

## Procedure (zero-downtime where possible)

1. **Prepare** the new value; store it in your password manager first.
2. **Edit `.env`** on the VPS (`chmod 600 .env`, owned by the bot user).
3. **Restart:** `sudo systemctl restart dipbot`.
4. **Verify:** `curl -s localhost:$PORT/healthz` → `ok:true`; check the panel
   loads and (for a key rotation) the new address shows in `status()`.
5. **Re-arm** if the wallet key changed (the bot boots disarmed by design).
6. **Revoke** the old credential at the provider.

### Wallet-key rotation (special)

1. Generate a new keypair **offline**; back it up separately (hardware/paper).
2. Fund the new wallet with gas SOL.
3. Update `SOLANA_PRIVATE_KEY`, restart, **Arm**, confirm the address.
4. Sweep remaining funds from the old wallet to the new one.
5. Retire the old key.

## Rules

- **Never** commit `.env`, `*.key`, `keypair*.json`, `wallet*.json` (enforced by
  `.gitignore` + the `gitleaks` CI job).
- **Never** paste a real key into chat, tickets, or logs.
- **Never** store secrets in `config.json` (the dashboard rejects secret keys).
- Rotate immediately if a secret ever appears in a log, screenshot, or commit.
- Keep `.env` at `chmod 600`, owned by the bot user, outside the web root.

## Verification checklist

- [ ] `.env` is git-ignored and absent from `git ls-files`
- [ ] `gitleaks` CI job is green on `main`
- [ ] `grep -r "SOLANA_PRIVATE_KEY" *.py` shows only `solana_wallet.load_secret`
- [ ] `status()` output contains no key material
- [ ] Rotation drill performed and documented (date + operator)
