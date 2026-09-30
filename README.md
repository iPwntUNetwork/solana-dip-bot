# 🤖 Solana Dip-Bot

A Python 3 paper/live trading bot that **buys the dip and sells the climb** across a volatile
coin universe (default: **SOL, WIF, JUP, BONK** — configurable in `config.json` → `assets`).

It runs a **paper simulation by default** (no keys, no funds needed) that trades live real-time
prices with fee + slippage charged on every fill, so paper PnL mirrors what a live account would
have shown. A **self-custody Solana live path** (Jupiter swaps) can be armed once the safety
rails are verified.

> ⚠️ **Status: all code-level P0/P1 items are closed; 3 operational items need your infra before real funds.**
> See [`docs/GO-LIVE-STATUS.md`](docs/GO-LIVE-STATUS.md) and the full audit in
> [`docs/audit-report.html`](docs/audit-report.html). Keep `dryrun=true` until the operational
> items (backup destination, alert webhook, HTTPS + dedicated RPC) are done.

---

## How it works

| Path | Name | What it does |
|------|------|--------------|
| **PATH-A** | Dip Ladder | Scales into dips in 3 rungs (L1/L2/L3) off the rolling high, confirmed by RSI + Bollinger %B + reversal tape. Falling-knife guard stands aside during violent flushes. |
| **PATH-B** | Climb Ladder | Scales out of climbs in 3 take-profit rungs + trailing stop + RSI-overbought trims + hard stop-loss. |
| **PATH-C** | Rotation | If one tape is clearly stronger (+4% momentum gap) and cash is low, frees weak capital for the stronger tape. |

**Honest-paper accounting:** every buy pays fee + slippage on entry, every sell pays fee + slippage
on exit, volatility widens slippage automatically, and unrealised PnL is marked net of exit costs.

**Risk manager:** per-asset position caps, total-invested cap, trade cooldown, max trades/hour,
daily-loss halt and max-drawdown halt (auto-pauses trading before ruin).

## Presets (switch live from the dashboard)

- **active** (default) — trades often: small dips qualify, lower score bar.
- **aggressive_growth** — max-gains compounding path.
- **balanced** — moderate dips, quicker profits, tighter stops.
- **conservative** — deep dips only, fast profits, tightest stops.

---

## Setup

### 1. Paper mode (default — no keys, no funds)

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python app.py
# open http://localhost:62500
```

The simulation auto-starts. Watch equity, holdings, signals and the trade journal update live.

### 2. Configure secrets

```bash
cp .env.example .env
nano .env          # set ADMIN_USER + a long random ADMIN_PASS
chmod 600 .env
```

`.env` is **git-ignored** and must never be committed. See `.env.example` for every supported
variable (admin auth, UA gate, Solana key, RPC URL, Jupiter key, port).

### 3. Run 24/7 on a VPS

```bash
bash vps-setup.sh          # creates .venv, installs deps, registers a systemd service
sudo systemctl status dipbot
sudo journalctl -u dipbot -f
```

Allow inbound TCP **62500** in your cloud firewall, then open `http://YOUR-VPS-IP:62500`.

### 4. Solana live trading (self-custody, real money)

1. Create a **fresh trading wallet** (Phantom/Solflare), fund it with a little SOL.
2. Create your **vault wallet** — copy its address.
3. In `.env`: `SOLANA_PRIVATE_KEY=<base58 private key>` (export the *private key*, **not** the
   recovery phrase), then `chmod 600 .env` and restart.
4. In the dashboard's **Solana live trading** card: paste the vault address, Save, keep
   **dry-run ON**, then **Arm live**. Watch DRYRUN fills in the log.
5. Roll out: dry-run a day → turn dry-run OFF with `max_trade_usd` ≤ $2 → raise caps later.
6. Hourly, free SOL above your starting floor is swept to the vault automatically.

Safety rails: per-trade + daily-loss caps, Jupiter-vs-feed price check, slippage cap, gas reserve
(never spends its last SOL), 3-strikes sweep halt, kill switch, and re-arm required after restart.

---

## Repository layout

```
.
├── app.py                 # Flask server + bot loop + REST API + auth/UA gate
├── bot.py                 # trading engine (paper + live), risk manager, backtester
├── live_solana.py         # Solana live engine: Jupiter swaps, sweeps, RPC health, kill switch
├── solana_wallet.py       # key loading, RPC client (retry/backoff), tx build/sign/broadcast/confirm
├── jupiter_exec.py        # Jupiter quote + versioned-tx construction
├── strategy.py            # dip-score + climb-exit signals
├── indicators.py          # RSI / Bollinger / MACD / momentum (pure python)
├── paper_wallet.py        # ledger: paper fills + real-fill booking
├── price_feed.py          # price source failover (Binance → Kraken → Coinbase → CoinGecko)
├── persist.py             # crash-safe atomic JSON state persistence
├── monitoring.py          # /healthz health snapshot, watchdog, webhook alerts, log rotation
├── config.json            # bank, fees, presets, risk limits, live caps
├── static/dashboard.html  # self-contained trading terminal UI
├── android-app/           # biometric-locked panel viewer (Kotlin)
├── tests/                 # pytest suite (106 tests)
├── scripts/               # backup.sh, restore.sh, backup_dest.py, parity_check.py
├── deploy/                # systemd units (dipbot-backup.service/.timer)
├── .github/workflows/     # CI: ruff + mypy + pytest + pip-audit + gitleaks
├── docs/                  # audit report, ops plan, go-live status, security/DR runbooks
├── .env.example           # every supported env var (placeholders only)
├── requirements.txt       # pinned + SHA-256 hashed
├── requirements-dev.txt   # CI tooling
├── pyproject.toml         # ruff / mypy / pytest config
└── vps-setup.sh
```

---

## Security

- The panel is **private by default**: every page/API route needs a login, and requests without
  the exact required User-Agent get a bare `404`.
- Login is brute-force protected (5 bad attempts per IP = 5-minute lockout).
- **The UA gate is obscurity, not security.** Over plain `http://` the password travels
  unencrypted. Before real funds: put the panel behind **Tailscale** or front it with
  Caddy/nginx + Let's Encrypt and set `COOKIE_SECURE=true`.
- **Never commit `.env`, private keys, or wallet JSON.** `.gitignore` blocks them; keep it that way.

---

## Development & CI

```bash
pip install -r requirements.txt -r requirements-dev.txt
ruff check .          # lint
mypy .                # types
pytest                # 106 unit tests
pip-audit -r requirements.txt   # dependency vulnerabilities
python scripts/parity_check.py  # paper-vs-live parity (exit 0 = OK)
```

CI (`.github/workflows/ci.yml`) runs all of the above plus a `gitleaks` secret scan on every PR
and push to `main`. Install runtime deps reproducibly with
`pip install --require-hashes -r requirements.txt`.

---

## Documentation

| Doc | What it is |
|-----|------------|
| [`docs/GO-LIVE-STATUS.md`](docs/GO-LIVE-STATUS.md) | Current P0/P1 status + what's still open |
| [`docs/audit-report.html`](docs/audit-report.html) | Full audit: 23 findings with severity, file/line, fix |
| [`docs/ops-plan.html`](docs/ops-plan.html) | Standing ops team: roles, cadence, incident runbook, change mgmt |
| [`docs/BACKUP-RESTORE.md`](docs/BACKUP-RESTORE.md) | Encrypted off-VPS backup + restore drill |
| [`docs/R2-BACKUP-SETUP.md`](docs/R2-BACKUP-SETUP.md) | **Cloudflare R2** backup: click-by-click bucket, token, env, verify |
| [`docs/SECRETS-ROTATION.md`](docs/SECRETS-ROTATION.md) | Secret inventory, rotation cadence, procedures |
| [`docs/PANEL-SECURITY.md`](docs/PANEL-SECURITY.md) | HTTPS/reverse-proxy + panel hardening |
| [`docs/p0-fixes.diff`](docs/p0-fixes.diff) | Unified diff of the P0 fixes applied to this codebase |

---

*Not financial advice. Crypto is volatile — never risk money you can't afford to lose.*
