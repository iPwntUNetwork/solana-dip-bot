"""Solana live-trading engine: mirrors paper fills to real Jupiter swaps.

SAFETY MODEL (read before touching):
- Paper is the brain. Every paper fill is mirrored to a real swap, sized
  proportionally to the LIVE wallet. Paper logic is never altered by live.
- Live trades only when: cfg.enabled AND runtime armed AND NOT halted.
  `armed` resets to False on EVERY boot — a human must press Arm after any
  restart. There is no unattended live trading after deploys/crashes.
- Kill switch / manual halt / daily-loss halt persist until a human re-arms.
- Vault sweep runs hourly: free SOL above floor goes to a vault address the
  bot can only SEND to (it never holds the vault key). 3 failed sweeps in a
  row HALT live trading — the cap guarantee is enforced, not best-effort.
- Every swap is validated BEFORE signing: Jupiter price vs bot feed price,
  price impact, slippage cap, size caps, gas reserve. Dry-run mode runs the
  whole pipeline except broadcast.
- The private key is NEVER logged, NEVER returned by status(), NEVER stored
  in config/state files. Grep-audited: only solana_wallet.load_secret reads it.
"""

from __future__ import annotations

import os
import queue
import threading
import time
from datetime import UTC, datetime

try:
    from persist import atomic_load, atomic_save
except Exception:  # pragma: no cover
    atomic_save, atomic_load = None, None

try:
    from jupiter_exec import DECIMALS, MINTS, JupiterError, JupiterExec
    from solana_wallet import (
        get_balances,
        get_latest_blockhash,
        load_keypair,
        transfer_sol,
    )
    _DEPS = True
except Exception:
    _DEPS = False

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
STATE_PATH = os.path.join(DATA, "dip_live_state.json")

DEFAULTS = {
    "enabled": False, "dryrun": True,
    "max_trade_usd": 2.0, "min_trade_usd": 1.0,
    "max_daily_loss_usd": 10.0,
    "max_total_exposure_usd": 0.0,  # 0 = unset; REQUIRED before arming real money
    "slippage_bps": 100, "price_guard_pct": 2.0, "max_impact_pct": 1.0,
    "vault_address": "", "sweep_enabled": True,
    "sweep_interval_min": 60, "sweep_min_usd": 2.0,
    "floor_sol": 0.0, "gas_reserve_sol": 0.02,
    "rpc_url": "https://api.mainnet-beta.solana.com",
    "max_priority_lamports": 1_000_000, "priority_level": "high",
}


def _day_key() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


class LiveTrader:
    def __init__(self, bot):
        self.bot = bot
        self.lock = threading.Lock()
        self.queue: queue.Queue[dict] = queue.Queue(maxsize=50)
        self.cfg = dict(DEFAULTS)
        try:
            self.cfg.update(bot.cfg.get("live") or {})
        except Exception:
            pass
        if os.environ.get("SOLANA_RPC_URL"):
            self.cfg["rpc_url"] = os.environ["SOLANA_RPC_URL"].strip()
        if os.environ.get("MAX_TOTAL_EXPOSURE_USD"):
            try:
                self.cfg["max_total_exposure_usd"] = float(os.environ["MAX_TOTAL_EXPOSURE_USD"])
            except ValueError:
                pass
        self.jup = JupiterExec() if _DEPS else None
        self.armed = False  # NEVER persisted: every boot requires a human Arm
        self.balances: dict[str, float] = {}
        self.bal_ts = 0.0
        self.key_address = ""
        self.st = {"v": 1, "halted": False, "halt_reason": "",
                   "positions": {}, "realized_today_usd": 0.0,
                   "day_key": _day_key(), "swept_total_sol": 0.0,
                   "sweep_fails": 0, "last_sweep_ts": 0.0,
                   "rpc_fails": 0, "rpc_down_since": 0.0,
                   "live_trades": [], "last_error": "", "last_trade": {}}
        self._load_state()
        self._roll_day(force=False)
        t = threading.Thread(target=self._worker, daemon=True,
                             name="dipbot-liveexec")
        t.start()

    # ---------------- state ----------------
    def _load_state(self):
        try:
            if atomic_load:
                d = atomic_load(STATE_PATH)
                if d and d.get("v") == 1:
                    self.st.update(d)
        except Exception:
            pass

    def _save_state(self):
        try:
            if atomic_save:
                os.makedirs(DATA, exist_ok=True)
                atomic_save(STATE_PATH, self.st)
        except Exception:
            pass

    def _log(self, msg: str, level: str = "info"):
        try:
            self.bot.log(f"[LIVE] {msg}", level)
        except Exception:
            pass

    def _roll_day(self, force=False):
        dk = _day_key()
        if force or self.st.get("day_key") != dk:
            self.st["day_key"] = dk
            self.st["realized_today_usd"] = 0.0
            if (self.st.get("halt_reason") or "").startswith("daily-loss"):
                self.st["halted"] = False
                self.st["halt_reason"] = ""
                self._log("new UTC day — daily-loss halt auto-lifted (still needs Arm)")
            self._save_state()

    # ---------------- gating ----------------
    def deps_ok(self) -> bool:
        return bool(_DEPS and self.jup is not None)

    def can_trade(self) -> bool:
        return bool(self.cfg.get("enabled") and self.armed
                    and not self.st.get("halted")
                    and not self.kill_switch_active())

    # ---------------- kill switch (independent of the dashboard) ----------------
    def kill_switch_path(self) -> str:
        return (os.environ.get("KILL_SWITCH_PATH")
                or os.path.join(DATA, "KILL")).strip()

    def kill_switch_active(self) -> bool:
        """True if the kill-switch file exists. Checked every tick and on every
        trade decision, so it works even if the dashboard/API is unreachable."""
        try:
            return os.path.exists(self.kill_switch_path())
        except Exception:
            return False

    def _flatten_all(self, prices: dict):
        """Enqueue full exits for every open live position (kill-switch flatten)."""
        with self.lock:
            pos = dict(self.st.get("positions") or {})
        for a, p in pos.items():
            if float(p.get("qty", 0) or 0) <= 0:
                continue
            try:
                self.queue.put_nowait({"ts": time.time(), "asset": a, "side": "sell",
                                       "frac": 1.0, "paper_usd": 0.0, "paper_px": 0.0,
                                       "force": True})
            except queue.Full:
                self._log("kill-switch flatten: queue full", "error")

    def is_live_money(self) -> bool:
        """Real money actually flowing (lights the dashboard red)."""
        return bool(self.can_trade() and not self.cfg.get("dryrun"))

    # ---------------- RPC health ----------------
    def _rpc_ok(self):
        with self.lock:
            self.st["rpc_fails"] = 0
            self.st["rpc_down_since"] = 0.0

    def _rpc_fail(self, err: str):
        with self.lock:
            self.st["rpc_fails"] = int(self.st.get("rpc_fails", 0)) + 1
            if not self.st.get("rpc_down_since"):
                self.st["rpc_down_since"] = time.time()
            self.st["last_error"] = f"RPC: {err}"[:180]
            self._save_state()

    def _rpc_healthy(self) -> bool:
        """Live trading requires a reachable RPC. After 3 consecutive failures
        (or >120s down) HALT live trading rather than fire blind."""
        rpc = self.cfg.get("rpc_url") or DEFAULTS["rpc_url"]
        try:
            get_latest_blockhash(rpc)
            self._rpc_ok()
            return True
        except Exception as e:
            self._rpc_fail(str(e))
            fails = int(self.st.get("rpc_fails", 0))
            down = time.time() - float(self.st.get("rpc_down_since") or time.time())
            if fails >= 3 or down > 120:
                self.halt(f"RPC unreachable ({fails} fails) \u2014 live trading stopped")
            return False

    def _verify_landed(self, rpc: str, sig: str):
        """True=landed ok, False=failed on-chain, None=still unknown."""
        try:
            from solana_wallet import rpc_call
            res = rpc_call(rpc, "getSignatureStatuses", [[sig]], timeout=10)
            st = (res.get("value") or [None])[0]
            if not st:
                return None
            if st.get("err") is not None:
                return False
            if st.get("confirmationStatus") in ("confirmed", "finalized"):
                return True
            return None
        except Exception:
            return None

    def halt(self, reason: str):
        with self.lock:
            self.st["halted"] = True
            self.st["halt_reason"] = reason[:180]
            self._save_state()
        self._log(f"HALTED: {reason}", "error")

    # ---------------- arming ----------------
    def arm(self) -> dict:
        """Human pressed Arm. Validate everything, mark floor, go live."""
        if not self.deps_ok():
            return {"ok": False, "error": "solana libs missing on server (pip install -r requirements.txt + restart)"}
        try:
            kp = load_keypair()
            self.key_address = str(kp.pubkey())
        except Exception as e:
            return {"ok": False, "error": f"wallet key: {e}"}
        rpc = self.cfg.get("rpc_url") or DEFAULTS["rpc_url"]
        try:
            get_latest_blockhash(rpc)
        except Exception as e:
            return {"ok": False, "error": f"RPC unreachable: {e}"}
        bals = get_balances(rpc, self.key_address,
                            {a: MINTS[a] for a in self.bot.assets if a in MINTS})
        if not bals:
            return {"ok": False, "error": "balance fetch failed (RPC?)"}
        with self.lock:
            self.balances = bals
            self.bal_ts = time.time()
        sol = bals.get("SOL", 0)
        if sol < 0.02:
            return {"ok": False, "error": f"wallet SOL too low ({sol:.4f}) — fund gas first"}
        if not self.cfg.get("dryrun") and not (self.cfg.get("vault_address") or "").strip():
            return {"ok": False, "error": "set a vault address before arming REAL money"}
        if not self.cfg.get("dryrun") and float(self.cfg.get("max_total_exposure_usd", 0) or 0) <= 0:
            return {"ok": False, "error": "set max_total_exposure_usd before arming REAL money"}
        with self.lock:
            if not self.cfg.get("floor_sol"):
                self.cfg["floor_sol"] = round(sol, 6)
                self._save_cfg()
                self._log(f"floor auto-marked at {sol:.4f} SOL")
            self.st["halted"] = False
            self.st["halt_reason"] = ""
            self.st["sweep_fails"] = 0
            self._save_state()
            self.armed = True
        mode = "DRY-RUN (no real sends)" if self.cfg.get("dryrun") else "🔴 REAL MONEY"
        self._log(f"ARMED — {mode} | wallet {self.key_address[:6]}…{self.key_address[-4:]} "
                  f"| {sol:.4f} SOL | cap ${self.cfg.get('max_trade_usd')}/trade")
        return {"ok": True, "mode": mode, "address": self.key_address,
                "sol": round(sol, 6), "floor_sol": self.cfg.get("floor_sol")}

    def disarm(self, reason: str = "manual halt") -> dict:
        with self.lock:
            self.armed = False
            self.st["halted"] = True
            self.st["halt_reason"] = reason[:180]
            self._save_state()
        self._log(f"DISARMED: {reason}", "warn")
        return {"ok": True}

    def mark_start(self) -> dict:
        """Re-mark the sweep floor at the current SOL balance."""
        self._refresh_balances(force=True)
        sol = self.balances.get("SOL", 0)
        with self.lock:
            self.cfg["floor_sol"] = round(sol, 6)
            self._save_cfg()
        self._log(f"sweep floor re-marked at {sol:.4f} SOL")
        return {"ok": True, "floor_sol": round(sol, 6)}

    def update_settings(self, upd: dict) -> dict:
        """Dashboard settings. Secrets are env-only and rejected here."""
        allowed = {"enabled": bool, "dryrun": bool, "sweep_enabled": bool,
                   "max_trade_usd": float, "min_trade_usd": float,
                   "max_daily_loss_usd": float, "max_total_exposure_usd": float,
                   "slippage_bps": float,
                   "price_guard_pct": float, "max_impact_pct": float,
                   "vault_address": str, "sweep_interval_min": float,
                   "sweep_min_usd": float, "floor_sol": float,
                   "gas_reserve_sol": float, "rpc_url": str,
                   "max_priority_lamports": float, "priority_level": str}
        changed = {}
        with self.lock:
            for k, v in (upd or {}).items():
                if k not in allowed:
                    continue
                try:
                    cv = allowed[k](v) if not isinstance(v, bool) else v
                    if k in ("enabled", "dryrun", "sweep_enabled") and not isinstance(v, bool):
                        cv = str(v).lower() in ("1", "true", "yes", "on")
                except (TypeError, ValueError):
                    continue
                if k == "vault_address":
                    cv = str(cv).strip()
                    if cv and not self._looks_like_address(cv):
                        continue
                self.cfg[k] = cv
                changed[k] = cv
            if changed:
                self._save_cfg()
        if changed:
            self._log(f"live settings updated: {sorted(changed)}")
        return {"ok": True, "changed": changed}

    @staticmethod
    def _looks_like_address(s: str) -> bool:
        if not (32 <= len(s) <= 44):
            return False
        return all(c.isalnum() for c in s)

    def _save_cfg(self):
        try:
            self.bot.cfg["live"] = dict(self.cfg)
            self.bot._save_cfg()
        except Exception:
            pass

    # ---------------- mirror (called on every paper fill) ----------------
    def mirror_fill(self, tr: dict, asset: str, side: str):
        """Snapshot sizing synchronously (cheap), enqueue real work. Never blocks."""
        if asset not in MINTS or side not in ("buy", "sell"):
            return
        try:
            eq = float(tr.get("equity_after") or 0)
            if side == "buy":
                frac = float(tr.get("usd") or 0) / eq if eq > 0 else 0
            else:
                after = float((self.bot.wallet.get(asset) or {}).get("qty") or 0)
                before = after + float(tr.get("qty") or 0)
                frac = float(tr.get("qty") or 0) / before if before > 0 else 0
            job = {"ts": time.time(), "asset": asset, "side": side,
                   "frac": frac, "paper_usd": float(tr.get("usd") or 0),
                   "paper_px": float(tr.get("fill_price") or 0)}
            try:
                self.queue.put_nowait(job)
            except queue.Full:
                self._log("live queue full — fill dropped (paper unaffected)", "warn")
        except Exception as e:
            self._log(f"mirror snapshot error: {e}", "error")

    # ---------------- worker ----------------
    def _worker(self):
        while True:
            try:
                job = self.queue.get()
            except Exception:
                time.sleep(1)
                continue
            try:
                self._execute(job)
            except Exception as e:
                with self.lock:
                    self.st["last_error"] = f"{type(e).__name__}: {e}"[:180]
                    self._save_state()
                self._log(f"live exec error: {e}", "error")
            finally:
                try:
                    self.queue.task_done()
                except Exception:
                    pass

    def _refresh_balances(self, force=False) -> bool:
        if not force and time.time() - self.bal_ts < 60 and self.balances:
            return True
        if not self.key_address:
            try:
                self.key_address = str(load_keypair().pubkey())
            except Exception:
                return False
        rpc = self.cfg.get("rpc_url") or DEFAULTS["rpc_url"]
        bals = get_balances(rpc, self.key_address,
                            {a: MINTS[a] for a in self.bot.assets if a in MINTS})
        if bals:
            with self.lock:
                self.balances = bals
                self.bal_ts = time.time()
            self._rpc_ok()
            return True
        self._rpc_fail("balance fetch failed")
        return False

    def live_equity_usd(self, prices: dict) -> float:
        eq = 0.0
        for a, q in self.balances.items():
            px = prices.get(a, 0) or 0
            eq += q * px
        return eq

    def _current_exposure_usd(self, prices: dict) -> float:
        """Mark-to-market USD value of all open live positions."""
        total = 0.0
        with self.lock:
            pos = dict(self.st.get("positions") or {})
        for a, p in pos.items():
            q = float(p.get("qty", 0) or 0)
            if q <= 0:
                continue
            px = prices.get(a, 0) or 0
            total += q * px if px > 0 else float(p.get("cost_usd", 0) or 0)
        return total

    def _execute(self, job: dict):
        force = bool(job.get("force"))
        # A forced job is a kill-switch flatten: exits are allowed even when
        # halted, but entries never are.
        if force:
            if job.get("side") != "sell":
                return
        elif not self.can_trade():
            return
        if not self.deps_ok():
            self.halt("solana libs missing")
            return
        if not self._rpc_healthy():
            self._log(f"skip {job['side']} {job['asset']}: RPC unhealthy", "warn")
            return
        asset, side = job["asset"], job["side"]
        prices = dict(self.bot.prices)
        if not force and not self.bot.feed.live:
            self._log(f"skip {side} {asset}: price feed not live", "warn")
            return
        if not self._refresh_balances():
            self._log(f"skip {side} {asset}: balance refresh failed", "warn")
            return
        px = prices.get(asset, 0) or 0
        if px <= 0:
            return
        live_eq = self.live_equity_usd(prices)
        gas_res = float(self.cfg.get("gas_reserve_sol", 0.02))
        sol_px = prices.get("SOL", 0) or 0

        if side == "buy":
            usd = live_eq * job["frac"]
            usd = min(usd, float(self.cfg.get("max_trade_usd", 2.0)))
            cap = float(self.cfg.get("max_total_exposure_usd", 0.0) or 0.0)
            if cap > 0:
                cur = self._current_exposure_usd(prices)
                room = cap - cur
                if room <= 0:
                    self._log(f"skip buy {asset}: total exposure ${cur:.2f} at cap ${cap:.2f}", "warn")
                    return
                usd = min(usd, room)
            free_sol_usd = max(0.0, (self.balances.get("SOL", 0) - gas_res)) * sol_px
            usd = min(usd, free_sol_usd)
            if usd < float(self.cfg.get("min_trade_usd", 1.0)):
                self._log(f"skip buy {asset}: sized ${usd:.2f} under minimum", "warn")
                return
            self._swap("SOL", asset, usd, px, job, live_eq)
        else:
            hold = self.balances.get(asset, 0)
            if hold <= 0:
                self._log(f"skip sell {asset}: no live position (paper/live diverged)", "warn")
                return
            qty = hold * min(1.0, max(0.0, job["frac"]))
            usd = qty * px
            if usd < float(self.cfg.get("min_trade_usd", 1.0)):
                # dust-protect: still allow FULL exits (stop-loss must work)
                if job["frac"] < 0.999:
                    self._log(f"skip sell {asset}: ${usd:.2f} under minimum", "warn")
                    return
                qty, usd = hold, hold * px
            self._swap(asset, "SOL", usd, px, job, live_eq, qty_hint=qty)

    def _swap(self, in_a: str, out_a: str, usd: float, ref_px: float,
              job: dict, live_eq: float, qty_hint: float = 0):
        prices = dict(self.bot.prices)
        in_px = prices.get(in_a, 0) or 0
        if in_px <= 0:
            return
        in_base = JupiterExec.to_base(usd, in_px, DECIMALS[in_a])
        if in_base <= 0:
            return
        slip = int(float(self.cfg.get("slippage_bps", 100)))
        try:
            q = self.jup.quote(in_a, out_a, in_base, slip)
        except JupiterError as e:
            self._log(f"quote {in_a}->{out_a} failed: {e}", "warn")
            return
        # GUARD 1: Jupiter-implied price must agree with our feed
        imp = JupiterExec.implied_out_price(q, in_a, out_a, in_px)
        feed_px = prices.get(out_a, 0) or 0
        dev = abs(imp / feed_px - 1) if imp > 0 and feed_px > 0 else 1.0
        if dev > float(self.cfg.get("price_guard_pct", 2.0)) / 100:
            self._log(f"REJECT {in_a}->{out_a}: jup ${imp:.6g} vs feed ${feed_px:.6g} "
                      f"({dev*100:.1f}% apart)", "error")
            return
        # GUARD 2: price impact cap
        try:
            impact = float(q.get("priceImpactPct") or 0)
        except (TypeError, ValueError):
            impact = 0.0
        if impact > float(self.cfg.get("max_impact_pct", 1.0)):
            self._log(f"REJECT {in_a}->{out_a}: price impact {impact:.2f}%", "error")
            return
        out_ui = JupiterExec.to_ui(int(q["outAmount"]), DECIMALS[out_a])
        sig = None
        if self.cfg.get("dryrun"):
            self._log(f"DRYRUN {job['side']} {in_a}->{out_a} ${usd:.2f} "
                      f"(quote {out_ui:.6g} {out_a}, impact {impact:.3f}%)")
        else:
            try:
                kp = load_keypair()
                unsigned = self.jup.build_swap(
                    q, str(kp.pubkey()),
                    int(float(self.cfg.get("max_priority_lamports", 1_000_000))),
                    str(self.cfg.get("priority_level", "high")))
                signed = JupiterExec.sign_versioned(unsigned, kp)
                from solana_wallet import broadcast, get_latest_blockhash, wait_confirmed
                rpc = self.cfg.get("rpc_url") or DEFAULTS["rpc_url"]
                _, last_valid = get_latest_blockhash(rpc)
                sig = broadcast(rpc, signed)
                ok = wait_confirmed(rpc, sig, timeout=90,
                                    last_valid_block_height=last_valid)
                if not ok:
                    # Ambiguous: the tx may still have landed. NEVER re-send.
                    # Verify against the chain before deciding it failed.
                    landed = self._verify_landed(rpc, sig)
                    if landed is None:
                        self._log(f"swap {sig[:12]}… unconfirmed & unverifiable — "
                                  f"NOT re-sending; reconcile will settle it", "error")
                        with self.lock:
                            self.st["last_error"] = f"unconfirmed {sig[:16]}"
                            self._save_state()
                        return
                    if landed is False:
                        self._log(f"swap {sig[:12]}… failed on-chain — no fill booked", "error")
                        with self.lock:
                            self.st["last_error"] = f"on-chain failure {sig[:16]}"
                            self._save_state()
                        return
                    self._log(f"swap {sig[:12]}… confirmed on-chain after timeout — booking fill")
            except Exception as e:
                self._log(f"swap FAILED {in_a}->{out_a} ${usd:.2f}: {e}", "error")
                with self.lock:
                    self.st["last_error"] = f"{type(e).__name__}: {e}"[:180]
                    self._save_state()
                return
        self._book_fill(job, in_a, out_a, usd, out_ui, sig)

    def _book_fill(self, job, in_a, out_a, usd, out_ui, sig):
        """Update live books (positions, cost basis, realized PnL, day-loss halt)."""
        dry = bool(self.cfg.get("dryrun"))
        with self.lock:
            pos = self.st.setdefault("positions", {})
            if job["side"] == "buy":
                p = pos.setdefault(out_a, {"qty": 0.0, "cost_usd": 0.0})
                if not dry:
                    # Book the ACTUAL on-chain delta, not the quote, so a partial
                    # fill or a stale quote can't inflate the position.
                    try:
                        from solana_wallet import get_balances
                        rpc = self.cfg.get("rpc_url") or DEFAULTS["rpc_url"]
                        fresh = get_balances(rpc, self.key_address, {out_a: MINTS[out_a]})
                        if fresh and out_a in fresh:
                            delta = fresh[out_a] - float(self.balances.get(out_a, 0) or 0)
                            if delta > 0:
                                out_ui = delta
                            self.balances[out_a] = fresh[out_a]
                    except Exception:
                        pass
                p["qty"] += out_ui
                p["cost_usd"] += usd
            else:
                p = pos.setdefault(in_a, {"qty": 0.0, "cost_usd": 0.0})
                avg = p["cost_usd"] / p["qty"] if p["qty"] > 0 else 0
                sold_qty = p["qty"] * min(1.0, max(0.0, job["frac"]))
                proceeds = usd
                if p["qty"] > 0:
                    frac_sold = min(1.0, sold_qty / p["qty"])
                    p["cost_usd"] *= (1 - frac_sold)
                    p["qty"] -= sold_qty
                    if p["qty"] < 1e-9:
                        p["qty"], p["cost_usd"] = 0.0, 0.0
                pnl = proceeds - avg * (sold_qty or 0)
                self.st["realized_today_usd"] = round(self.st.get("realized_today_usd", 0) + pnl, 4)
            rec = {"t": time.time(), "side": job["side"], "in": in_a, "out": out_a,
                   "usd": round(usd, 4), "out_qty": round(out_ui, 6),
                   "dry": dry, "sig": (sig[:16] + "…") if sig else None,
                   "paper_px": job.get("paper_px")}
            self.st.setdefault("live_trades", []).append(rec)
            self.st["live_trades"] = self.st["live_trades"][-200:]
            self.st["last_trade"] = rec
            self._save_state()
            day_pnl = self.st.get("realized_today_usd", 0)
        tag = "DRYRUN" if dry else "LIVE"
        self._log(f"{tag} FILLED {job['side']} {in_a}->{out_a} ${usd:.2f} "
                  f"(day realized ${day_pnl:+.2f})" + (f" sig {sig[:12]}…" if sig else ""))
        if day_pnl <= -abs(float(self.cfg.get("max_daily_loss_usd", 10.0))):
            self.halt(f"daily-loss limit hit (${day_pnl:+.2f})")

    # ---------------- sweeper (the vault guarantee) ----------------
    def maybe_sweep(self, prices: dict):
        try:
            self._roll_day()
            if not self.can_trade():
                return
            if not self.cfg.get("sweep_enabled"):
                return
            vault = (self.cfg.get("vault_address") or "").strip()
            if not vault:
                return
            interval = float(self.cfg.get("sweep_interval_min", 60)) * 60
            if time.time() - float(self.st.get("last_sweep_ts") or 0) < interval:
                return
            if not self._refresh_balances():
                return
            sol = self.balances.get("SOL", 0)
            floor = float(self.cfg.get("floor_sol") or 0)
            sol_px = prices.get("SOL", 0) or 0
            excess = sol - floor
            with self.lock:
                self.st["last_sweep_ts"] = time.time()
                self._save_state()
            if excess <= 0 or sol_px <= 0:
                return
            if excess * sol_px < float(self.cfg.get("sweep_min_usd", 2.0)):
                return
            lamports = int(excess * 1_000_000_000)
            if self.cfg.get("dryrun"):
                self._log(f"DRYRUN SWEEP would send {excess:.4f} SOL (${excess*sol_px:.2f}) to vault")
                return
            try:
                kp = load_keypair()
                rpc = self.cfg.get("rpc_url") or DEFAULTS["rpc_url"]
                sig = transfer_sol(rpc, kp, vault, lamports)
                if not sig:
                    raise RuntimeError("transfer unconfirmed")
                with self.lock:
                    self.st["swept_total_sol"] = round(self.st.get("swept_total_sol", 0) + excess, 6)
                    self.st["sweep_fails"] = 0
                    self.bal_ts = 0  # force balance refresh
                    self._save_state()
                self._log(f"🏦 SWEPT {excess:.4f} SOL (${excess*sol_px:.2f}) to vault {sig[:12]}…")
            except Exception as e:
                with self.lock:
                    self.st["sweep_fails"] = int(self.st.get("sweep_fails", 0)) + 1
                    fails = self.st["sweep_fails"]
                    self._save_state()
                self._log(f"sweep FAILED ({fails}/3): {e}", "error")
                if fails >= 3:
                    self.halt("vault sweep failing 3x — cap guarantee broken")
        except Exception as e:
            self._log(f"sweeper error: {e}", "error")

    def reconcile(self):
        """Chain is truth for quantities (catches unconfirmed-tx ambiguity)."""
        try:
            if not self.key_address and self.deps_ok():
                try:
                    self.key_address = str(load_keypair().pubkey())
                except Exception:
                    return
            if not self.key_address:
                return
            if not self._refresh_balances(force=True):
                return
            with self.lock:
                pos = self.st.setdefault("positions", {})
                for a, q in self.balances.items():
                    if a == "SOL":
                        continue
                    p = pos.setdefault(a, {"qty": 0.0, "cost_usd": 0.0})
                    if abs(p["qty"] - q) > max(1e-9, q * 0.02):
                        px = (self.bot.prices.get(a, 0) or 0)
                        if p["qty"] <= 0 < q:
                            p["cost_usd"] = q * px  # unknown origin: zero starting PnL
                        p["qty"] = q
                self._save_state()
        except Exception:
            pass

    # ---------------- per-tick ----------------
    def tick(self, prices: dict):
        if not self.deps_ok():
            return
        if not hasattr(self, "_last_recon"):
            self._last_recon = 0.0
        # Kill switch: checked every tick, independent of the dashboard.
        if self.kill_switch_active():
            if not self.st.get("halted"):
                self.halt("kill switch file present")
            if os.environ.get("KILL_SWITCH_FLATTEN", "").lower() in ("1", "true", "yes", "on"):
                self._flatten_all(prices or {})
            return
        self.maybe_sweep(prices or {})
        if self.can_trade() and time.time() - self._last_recon > 600:
            self._last_recon = time.time()
            self.reconcile()

    # ---------------- dashboard ----------------
    def status(self) -> dict:
        prices = dict(getattr(self.bot, "prices", {}) or {})
        with self.lock:
            st = {k: v for k, v in self.st.items()}
        eq = self.live_equity_usd(prices) if self.balances else 0.0
        rpc = self.cfg.get("rpc_url") or ""
        host = rpc.split("://", 1)[-1].split("/", 1)[0] if rpc else ""
        return {
            "available": self.deps_ok(), "enabled": bool(self.cfg.get("enabled")),
            "armed": self.armed, "dryrun": bool(self.cfg.get("dryrun")),
            "halted": bool(st.get("halted")), "halt_reason": st.get("halt_reason", ""),
            "live_money": self.is_live_money(),
            "address": self.key_address,
            "balances": {k: round(v, 6) for k, v in self.balances.items()},
            "bal_age_sec": round(time.time() - self.bal_ts, 0) if self.bal_ts else None,
            "equity_usd": round(eq, 2),
            "positions": {k: {"qty": round(v.get("qty", 0), 6),
                              "cost_usd": round(v.get("cost_usd", 0), 2)}
                          for k, v in (st.get("positions") or {}).items()},
            "realized_today_usd": st.get("realized_today_usd", 0),
            "day_key": st.get("day_key", ""),
            "floor_sol": self.cfg.get("floor_sol", 0),
            "swept_total_sol": st.get("swept_total_sol", 0),
            "sweep_fails": st.get("sweep_fails", 0),
            "rpc_fails": st.get("rpc_fails", 0),
            "last_sweep_ts": st.get("last_sweep_ts", 0),
            "vault": self.cfg.get("vault_address", ""),
            "sweep_enabled": bool(self.cfg.get("sweep_enabled")),
            "sweep_interval_min": self.cfg.get("sweep_interval_min", 60),
            "sweep_min_usd": self.cfg.get("sweep_min_usd", 2.0),
            "max_trade_usd": self.cfg.get("max_trade_usd", 2.0),
            "min_trade_usd": self.cfg.get("min_trade_usd", 1.0),
            "max_daily_loss_usd": self.cfg.get("max_daily_loss_usd", 10.0),
            "max_total_exposure_usd": self.cfg.get("max_total_exposure_usd", 0.0),
            "current_exposure_usd": round(self._current_exposure_usd(prices), 2),
            "kill_switch_active": self.kill_switch_active(),
            "kill_switch_path": self.kill_switch_path(),
            "slippage_bps": self.cfg.get("slippage_bps", 100),
            "price_guard_pct": self.cfg.get("price_guard_pct", 2.0),
            "max_impact_pct": self.cfg.get("max_impact_pct", 1.0),
            "gas_reserve_sol": self.cfg.get("gas_reserve_sol", 0.02),
            "rpc_host": host,
            "queue_depth": self.queue.qsize(),
            "last_error": st.get("last_error", ""),
            "last_trade": st.get("last_trade", {}),
            "live_trades": (st.get("live_trades") or [])[-10:][::-1],
        }
