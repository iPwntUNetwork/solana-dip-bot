# Go-Live Status — Solana Dip-Bot

**Verdict: ⛔ NOT READY for real funds.** Keep `live.dryrun = true` until every open P0 is closed.

_Last updated: 2026-10-01 · Source: full codebase audit (see `audit-report.html`)_

---

## Summary

The codebase is genuinely well-architected for a solo bot — paper-first mirroring, arm-on-boot,
vault sweep, price guards, atomic state persistence. The audit found **23 issues**:

| Severity | Count | Fixed in this codebase | Still open |
|----------|-------|------------------------|------------|
| **P0** (blockers) | 9 | 6 | **3** |
| **P1** (high) | 8 | 4 | **4** |
| **P2** (nice-to-have) | 6 | 0 | 6 |

**Good news:** no hardcoded secrets or private keys anywhere in the repo, `.env` is absent, the
private key is read in exactly one place (`solana_wallet.load_secret()`), and `pip-audit` reports
**no known dependency vulnerabilities**.

---

## P0 — blockers (must close before live capital)

| # | Issue | Status |
|---|-------|--------|
| 1 | No automated tests / CI / paper-live parity harness — every change is a blind deploy | ⬜ **OPEN** |
| 2 | No monitoring, alerting or heartbeat — a 3am crash or halt goes unnoticed | ⬜ **OPEN** |
| 3 | No backups / DR — state and key live only on the VPS | ⬜ **OPEN** |
| 4 | No RPC failover — single public endpoint, rate-limit prone | ✅ fixed (retry + backoff + pooled session) |
| 5 | No RPC-health gate before firing | ✅ fixed (halts after 3 fails / 120s down) |
| 6 | Unconfirmed tx could be re-sent (double-spend risk) | ✅ fixed (on-chain verify, never re-send) |
| 7 | Position booked from quote, not on-chain delta | ✅ fixed (books actual chain delta) |
| 8 | Wildcard CORS on an authenticated panel | ✅ fixed (same-origin unless `ALLOWED_ORIGIN` set) |
| 9 | No live total-exposure cap / no independent kill switch | ⬜ **OPEN** |

## P1 — high (close or risk-accept in writing)

| # | Issue | Status |
|---|-------|--------|
| 1 | Dashboard XSS via unescaped logs/reasons | ✅ fixed (`esc()` on all injected strings) |
| 2 | Live-engine exception could kill the paper loop | ✅ fixed (isolated try/except) |
| 3 | Session pruning logged everyone out | ✅ fixed (prune oldest, keep newest 100) |
| 4 | Token balance mis-read as zero could block a stop-loss | ✅ fixed (raw-balance fallback) |
| 5 | Unpinned dependencies | ⬜ OPEN |
| 6 | No HTTPS enforcement / secrets rotation | ⬜ OPEN |
| 7 | Unverified paper/live parity | ⬜ OPEN |
| 8 | No log rotation | ⬜ OPEN |

## P2 — nice-to-have

Type hints, structured logging, metrics export, config schema validation, graceful shutdown,
dependency lockfile. See `audit-report.html` for the full list.

---

## Recommended path to live

1. **Keep `dryrun=true`.** Do not arm live until the 3 open P0s are closed.
2. Close the open P0s over ~2 weeks:
   - **Tests + CI:** pytest suite for indicators/strategy/paper_wallet/live sizing + a GitHub
     Actions gate (ruff, mypy, pytest, pip-audit, bandit, gitleaks).
   - **Monitoring:** `/healthz` endpoint + heartbeat + alert on halt/crash/stuck position.
   - **Backups:** nightly encrypted backup of `data/` + key material, with a tested restore drill.
   - **Exposure cap + kill switch:** hard live total-exposure ceiling and a filesystem kill switch
     independent of the dashboard.
3. **Canary live** at `max_trade_usd ≤ $2`, `max_daily_loss_usd ≤ $10`, watching parity.
4. **Raise caps only** after paper/live parity and realized PnL look right.
5. **Never** raise caps and change strategy in the same week.

---

## Change-management rule (from the ops plan)

Every change: issue → branch → PR → CI gates → 2 reviews → 24h paper soak → canary → full deploy
→ monitor → tagged release. Emergency hotfixes follow the same path with a post-mortem.
See `ops-plan.html` for the full runbook and on-call/incident process.

---

*Not financial advice. Crypto is volatile — never risk money you can't afford to lose.*
