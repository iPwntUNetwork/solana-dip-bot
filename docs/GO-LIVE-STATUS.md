# Go-Live Status — Solana Dip-Bot

**Verdict: 🟡 CONDITIONALLY READY — all code-level P0/P1 items are closed; 3 operational items need your infra before real funds.**

_Last updated: 2026-10-01 · Source: full codebase audit + remediation Phases 1–5 (see `audit-report.html`)_

---

## Summary

The codebase is genuinely well-architected for a solo bot — paper-first mirroring, arm-on-boot,
vault sweep, price guards, atomic state persistence. The audit found **23 issues**; the
remediation programme (5 PRs) has now closed **every code-level P0 and P1**.

| Severity | Count | Closed | Open (needs your infra) |
|----------|-------|--------|--------------------------|
| **P0** (blockers) | 9 | 9 | 0 code · 3 operational |
| **P1** (high) | 8 | 8 | 0 |
| **P2** (nice-to-have) | 6 | 0 | 6 (tech-debt, non-blocking) |

**Good news:** no hardcoded secrets or private keys anywhere in the repo, `.env` is absent, the
private key is read in exactly one place (`solana_wallet.load_secret()`), and `pip-audit` reports
**no known dependency vulnerabilities**.

---

## P0 — blockers

| # | Issue | Status |
|---|-------|--------|
| 1 | No automated tests / CI / parity harness | ✅ **CLOSED** — 106 tests + CI gate (ruff/mypy/pytest/pip-audit/gitleaks) + `scripts/parity_check.py` (PR #1, #5) |
| 2 | No monitoring, alerting or heartbeat | ✅ **CLOSED** — `/healthz`, watchdog, webhook alerts, log rotation (PR #2) |
| 3 | No backups / DR | ✅ **CLOSED (code)** — encrypted off-VPS backup + restore + runbook (PR #4); **Cloudflare R2 destination wired** (`scripts/backup.sh` + `scripts/backup_dest.py`, PR #7). ⚠️ **needs your R2 bucket + token** → `docs/R2-BACKUP-SETUP.md` |
| 4 | No RPC failover | ✅ fixed (retry + backoff + pooled session) |
| 5 | No RPC-health gate before firing | ✅ fixed (halts after 3 fails) |
| 6 | Unconfirmed tx could be re-sent (double-spend) | ✅ fixed (on-chain verify, never re-send) |
| 7 | Position booked from quote, not on-chain delta | ✅ fixed (books actual chain delta) |
| 8 | Wildcard CORS on an authenticated panel | ✅ fixed (same-origin unless `ALLOWED_ORIGIN` set) |
| 9 | No live total-exposure cap / no independent kill switch | ✅ **CLOSED** — `max_total_exposure_usd` + filesystem `KILL` switch (PR #3) |

## P1 — high

| # | Issue | Status |
|---|-------|--------|
| 1 | Dashboard XSS via unescaped logs/reasons | ✅ fixed (`esc()` on all injected strings) |
| 2 | Live-engine exception could kill the paper loop | ✅ fixed (isolated try/except) |
| 3 | Session pruning logged everyone out | ✅ fixed (prune oldest, keep newest 100) |
| 4 | Token balance mis-read as zero could block a stop-loss | ✅ fixed (raw-balance fallback) |
| 5 | Unpinned dependencies | ✅ **CLOSED** — pinned + SHA-256 hashed; wrong `solana` dep fixed (PR #5) |
| 6 | No HTTPS enforcement / secrets rotation | ✅ **CLOSED** — security headers + `docs/PANEL-SECURITY.md` + `docs/SECRETS-ROTATION.md` (PR #5) |
| 7 | Unverified paper/live parity | ✅ **CLOSED** — `scripts/parity_check.py` (PR #5) |
| 8 | No log rotation | ✅ **CLOSED** — size-based rotation in `monitoring.py` (PR #2) |

## P2 — nice-to-have (non-blocking tech-debt)

Type hints on legacy modules, structured logging, metrics export, config schema validation,
graceful shutdown, dependency lockfile. See `audit-report.html`.

---

## ⚠️ What still needs YOU (operational, not code)

These cannot be completed in the sandbox — they need real infrastructure/credentials:

1. **Backup destination** — **Cloudflare R2 is now wired** (`s3://` support in `scripts/backup.sh`,
   classification in `scripts/backup_dest.py`). What remains is *your* side: create the bucket +
   bucket-scoped R2 API token, drop the credentials in `/etc/dipbot/backup.env`, and enable the
   daily timer. → **`docs/R2-BACKUP-SETUP.md`** (click-by-click)
2. **Alert webhook** — set `ALERT_WEBHOOK_URL` (Slack/Discord/ntfy) so the watchdog can reach you.
3. **HTTPS + real RPC** — front the panel with Caddy/nginx + TLS (`COOKIE_SECURE=true`,
   `ENABLE_HSTS=true`), and set a dedicated `SOLANA_RPC_URL` (Helius/QuickNode) instead of the
   public endpoint. → `docs/PANEL-SECURITY.md`

---

## Recommended path to live

1. **Keep `dryrun=true`** until the 3 operational items above are done.
2. **Canary live** at `max_trade_usd ≤ $2`, `max_daily_loss_usd ≤ $10`,
   `max_total_exposure_usd ≤ $25`, watching parity + realized PnL.
3. **Raise caps only** after paper/live parity and realized PnL look right.
4. **Never** raise caps and change strategy in the same week.

---

## Change-management rule (from the ops plan)

Every change: issue → branch → PR → CI gates → 2 reviews → 24h paper soak → canary → full deploy
→ monitor → tagged release. Emergency hotfixes follow the same path with a post-mortem.
See `ops-plan.html` for the full runbook and on-call/incident process.

---

*Not financial advice. Crypto is volatile — never risk money you can't afford to lose.*
