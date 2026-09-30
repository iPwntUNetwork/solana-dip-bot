"""Dip-bot: multi-coin dip-buy / climb-sell PAPER trader.

Real live prices in, simulated money. Every fill applies taker fee +
slippage so paper PnL mirrors live PnL. This build places no real orders.
"""

from __future__ import annotations

import csv
import json
import os
import threading
import time
from collections import deque
from datetime import UTC, datetime

from paper_wallet import PaperWallet
from price_feed import PriceFeed
from strategy import DipClimbStrategy

try:
    from live_solana import LiveTrader
except Exception:
    LiveTrader = None  # live trading unavailable (paper unaffected)

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
os.makedirs(DATA, exist_ok=True)


def now_iso():
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


class Bot:
    def __init__(self, config_path: str = None):
        self.config_path = config_path or os.path.join(BASE, "config.json")
        with open(self.config_path) as f:
            self.cfg = json.load(f)
        self.preset_name = self.cfg.get("strategy_preset", self.cfg.get("preset", "aggressive_growth"))
        self._load_preset()

        self.feed = PriceFeed()
        self.wallet = PaperWallet(
            starting_cash=self.cfg.get("starting_cash", 100.0),
            fee_rate=self.cfg.get("fee_rate", 0.001),
            slippage_rate=self.cfg.get("slippage_rate", 0.0008))

        self.assets: list[str] = self.cfg.get("assets", ["SOL", "WIF", "JUP", "BONK"])
        self.history: dict[str, deque] = {a: deque(maxlen=600) for a in self.assets}
        self.prices: dict[str, float] = {a: 0.0 for a in self.assets}
        self.indicators: dict[str, dict] = {}

        self.trades: list[dict] = []
        self.equity_curve: list[dict] = []
        self.logs = deque(maxlen=250)
        self.lock = threading.Lock()

        self.running = True            # simulation auto-runs
        self.mode = "SIMULATION-PAPER"
        self.last_tick_ts = 0.0         # diagnostics: last completed tick
        self.tick_count = 0
        self.start_ts = time.time()
        # Solana live engine (additive: absent/off keeps pure paper mode)
        try:
            self.live = LiveTrader(self) if LiveTrader else None
        except Exception as e:
            self.live = None
            try:
                self.log(f"live engine offline: {e}", "warn")
            except Exception:
                pass

        # per-asset position extras
        self.pos: dict[str, dict] = {
            a: {"sold_rungs": [], "peak": 0.0, "entry_time": 0.0,
                "last_trade_ts": 0.0, "last_buy_level": None} for a in self.assets}
        self.trade_times = deque(maxlen=100)
        self.peak_equity = self.wallet.starting_cash
        self.day_start_equity = self.wallet.starting_cash
        self.day_key = self._day_key()
        self.halted = False
        self.halt_reason = ""
        self.last_rotation_check = 0
        self._stale_ticks = 0
        self.scans = 0
        self.near_miss = 0
        self.closest = {"asset": "—", "score": 0.0, "drop": 0.0,
                        "need": 0.0, "ts": 0.0}

        self._warmup()
        self.log(f"Bot initialised — SIMULATION-PAPER | ${self.wallet.starting_cash:.2f} paper cash | "
                 f"preset={self.preset_name} | tick every {self.cfg.get('tick_interval_sec', 5)}s | "
                 f"assets={','.join(self.assets)} | running={self.running} halted={self.halted}")

    # ---------------- config ----------------
    def _load_preset(self):
        p = self.cfg["presets"][self.preset_name]
        self.dip_cfg, self.climb_cfg, self.risk_cfg = p["dip_buy"], p["climb_sell"], p["risk"]
        self.strategy = DipClimbStrategy(self.dip_cfg, self.climb_cfg)

    def set_preset(self, name: str) -> bool:
        if name not in self.cfg.get("presets", {}):
            return False
        with self.lock:
            self.preset_name = name
            self.cfg["strategy_preset"] = name
            self._load_preset()
            self.halted = False
            self.halt_reason = ""
            self._save_cfg()
            self.log(f"Strategy preset switched to {name}")
        return True

    def update_live_params(self, updates: dict):
        """Update a few tunables live from the dashboard (dip/sell/risk)."""
        with self.lock:
            for k, v in updates.items():
                try:
                    v = float(v)
                except (TypeError, ValueError):
                    continue
                if k in self.dip_cfg and isinstance(self.dip_cfg[k], (int, float)):
                    self.dip_cfg[k] = v
                elif k in self.climb_cfg and isinstance(self.climb_cfg[k], (int, float)):
                    self.climb_cfg[k] = v
                elif k in self.risk_cfg and isinstance(self.risk_cfg[k], (int, float)):
                    self.risk_cfg[k] = v
                elif k in ("fee_rate", "slippage_rate", "min_trade_usd",
                           "max_position_pct", "cooldown_sec", "max_trades_per_hour"):
                    self.cfg[k] = v
                    if k == "fee_rate":
                        self.wallet.fee_rate = v
                    if k == "slippage_rate":
                        self.wallet.slippage_rate = v
            self.cfg["presets"][self.preset_name]["dip_buy"] = self.dip_cfg
            self.cfg["presets"][self.preset_name]["climb_sell"] = self.climb_cfg
            self.cfg["presets"][self.preset_name]["risk"] = self.risk_cfg
            self._save_cfg()
            self.log(f"Live params updated: {updates}")

    def _save_cfg(self):
        try:
            with open(self.config_path, "w") as f:
                json.dump(self.cfg, f, indent=2)
        except Exception:
            pass

    # ---------------- persistence ----------------
    def _state_path(self):
        return os.path.join(DATA, "dip_state.json")

    def save_state(self) -> bool:
        try:
            from persist import atomic_save
            atomic_save(self._state_path(), {
                "v": 1, "saved_ts": time.time(),
                "wallet": self.wallet.to_dict(),
                "trades": self.trades[-500:],
                "equity_curve": self.equity_curve[-3000:],
                "history": {a: list(self.history[a])[-600:] for a in self.assets},
                "pos": self.pos,
                "trade_times": list(self.trade_times),
                "tick_count": self.tick_count, "start_ts": self.start_ts,
                "peak_equity": self.peak_equity,
                "day_start_equity": self.day_start_equity, "day_key": self.day_key,
                "halted": self.halted, "halt_reason": self.halt_reason,
                "running": self.running, "scans": self.scans,
                "near_miss": self.near_miss, "closest": self.closest,
                "logs": list(self.logs)[-60:],
            })
            return True
        except Exception as e:
            try:
                self.log(f"state save failed: {e}", "warn")
            except Exception:
                pass
            return False

    def _load_state(self) -> bool:
        try:
            from persist import atomic_load
            d = atomic_load(self._state_path())
            if not d or d.get("v") != 1:
                return False
            self.wallet.from_dict(d.get("wallet", {}))
            for a in list(self.wallet.holdings.keys()):
                if a not in self.assets:
                    del self.wallet.holdings[a]  # delisted (e.g. LTC) — drop stale paper holding
            self.trades = d.get("trades", []) or []
            self.equity_curve = d.get("equity_curve", []) or []
            for a in self.assets:
                if a in (d.get("history") or {}):
                    self.history[a].extend(float(x) for x in d["history"][a][-600:])
            for a in self.assets:
                if a in (d.get("pos") or {}):
                    self.pos[a].update(d["pos"][a])
            self.trade_times = deque(d.get("trade_times", []) or [], maxlen=100)
            self.tick_count = int(d.get("tick_count", 0))
            self.start_ts = float(d.get("start_ts", time.time()))
            self.peak_equity = float(d.get("peak_equity", self.wallet.starting_cash))
            self.day_start_equity = float(d.get("day_start_equity",
                                                self.wallet.starting_cash))
            self.day_key = d.get("day_key", self._day_key())
            self.halted = bool(d.get("halted", False))
            self.halt_reason = d.get("halt_reason", "")
            self.running = bool(d.get("running", True))
            self.scans = int(d.get("scans", 0))
            self.near_miss = int(d.get("near_miss", 0))
            self.closest = d.get("closest") or self.closest
            for e in d.get("logs", []) or []:
                self.logs.append(e)
            self.log(f"Restored session: {len(self.trades)} trades, "
                     f"{self.tick_count} ticks, cash ${self.wallet.cash:.2f}")
            return True
        except Exception as e:
            try:
                self.log(f"state load failed ({e}) — starting fresh", "warn")
            except Exception:
                pass
            return False

    # ---------------- setup ----------------
    def _warmup(self):
        restored = self._load_state()
        if not restored:
            try:
                hist = self.feed.warmup_history(200, self.assets)
                for a in self.assets:
                    for c in hist.get(a, []):
                        self.history[a].append(float(c))
            except Exception as e:
                self.log(f"Warmup history unavailable ({e}); seeding from live ticks")
        px = self.feed.get_prices()
        missing = [a for a in self.assets if not px.get(a)]
        if missing:
            self.log(f"warmup: no price for {','.join(missing)} — skipped (check asset list)")
        for a in self.assets:
            if not px.get(a):
                continue
            if not self.history[a]:
                self.history[a].extend([px[a]] * 30)
            self.prices[a] = px[a]
        self._snapshot_equity()

    def _day_key(self):
        return datetime.now(UTC).strftime("%Y-%m-%d")

    def log(self, msg: str, level: str = "info"):
        entry = {"ts": time.time(), "time": now_iso(), "level": level, "msg": msg}
        self.logs.append(entry)
        try:
            log_path = os.path.join(DATA, "bot.log")
            try:
                from monitoring import rotate_log_if_needed
                rotate_log_if_needed(log_path)
            except Exception:
                pass
            with open(log_path, "a") as f:
                f.write(f"[{entry['time']}] [{level.upper()}] {msg}\n")
        except Exception:
            pass

    # ---------------- main loop ----------------
    def tick(self):
        with self.lock:
            if not self.running or self.halted:
                return
            self.tick_count += 1
            self.last_tick_ts = time.time()
            # new day rollover
            dk = self._day_key()
            if dk != self.day_key:
                self.day_key = dk
                self.day_start_equity = self.wallet.equity(self.prices)

            px = self.feed.get_prices()
            for a in self.assets:
                if px.get(a):
                    self.prices[a] = px[a]
                    self.history[a].append(px[a])

            # indicators per asset
            for a in self.assets:
                closes = list(self.history[a])
                if len(closes) >= 5:
                    self.indicators[a] = self.strategy.snapshot(closes)

            # stale feed: hold prices, pause trading (honest paper — never fill on fake data)
            if not self.feed.live:
                self._stale_ticks += 1
                if self._stale_ticks % 12 == 1:
                    self.log(f"price feed {self.feed.source} — holding, trading paused", "warn")
                self._snapshot_equity()
                return
            if self._stale_ticks:
                self.log("price feed recovered — resuming live trading")
                self._stale_ticks = 0

            # risk halts
            if self._risk_halted():
                return

            signals = {}
            for a in self.assets:
                if a in self.indicators:
                    signals[a] = self._evaluate_asset(a)

            # PATH-C rotation: if both want cash and one tape is clearly stronger, prioritise it
            self._maybe_rotate(signals)
            self._snapshot_equity()

    def _risk_halted(self) -> bool:
        if not self.risk_cfg.get("enable_halts", True):
            return False
        eq = self.wallet.equity(self.prices)
        self.peak_equity = max(self.peak_equity, eq)
        dd = (self.peak_equity - eq) / self.peak_equity * 100 if self.peak_equity else 0
        if dd >= self.risk_cfg.get("max_drawdown_halt_pct", 25):
            return self._halt(f"MAX-DRAWDOWN halt: -{dd:.1f}% from peak equity (protection stop)")
        day_pnl = (eq / self.day_start_equity - 1) * 100 if self.day_start_equity else 0
        if day_pnl <= -abs(self.risk_cfg.get("daily_loss_halt_pct", 12)):
            return self._halt(f"DAILY-LOSS halt: {day_pnl:.1f}% today (protection stop — resume from dashboard)")
        return False

    def _halt(self, reason: str) -> bool:
        self.halted = True
        self.halt_reason = reason
        self.log(reason, "warn")
        return True

    # ---------------- per-asset evaluation ----------------
    def _evaluate_asset(self, asset: str) -> dict:
        ind = self.indicators[asset]
        price = ind["price"]
        _closes = list(self.history[asset])
        vol = ind.get("volatility", 0.0)
        holding = self.wallet.get(asset)
        qty = holding["qty"]
        avg = holding["avg_entry"]
        P = self.pos[asset]

        # track peak since entry for trailing stop
        if qty > 0:
            if P["peak"] <= 0:
                P["peak"] = price
            P["peak"] = max(P["peak"], price)
        else:
            P["peak"] = 0.0
            if P["sold_rungs"]:
                P["sold_rungs"] = []
                P["last_buy_level"] = None

        # ---- PATH-B exits first (protect + bank) ----
        if qty > 0:
            hold_secs = time.time() - (P["entry_time"] or time.time())
            sig = self.strategy.exit_signal(ind, avg, P["peak"], hold_secs, P["sold_rungs"])
            if sig and self._can_trade(asset, "sell"):
                tr = self.wallet.sell(asset, price, fraction=sig["fraction"],
                                      volatility_pct=vol, reason=f"PATH-B {sig['reason']}",
                                      meta={"profit_pct": round((price / avg - 1) * 100, 3),
                                            "rsi": round(ind["rsi"], 1)})
                if tr:
                    self._record_trade(tr, asset, "sell")
                    if sig["rung"] in (0, 1, 2) and sig["rung"] not in P["sold_rungs"]:
                        P["sold_rungs"].append(sig["rung"])
                    if self.wallet.get(asset)["qty"] <= 0:
                        P["sold_rungs"], P["peak"], P["last_buy_level"] = [], 0.0, None
                    return {"action": "sell", "reason": sig["reason"]}

        # ---- PATH-A dip buys ----
        score, reasons = self.strategy.dip_score(ind)
        level = self.strategy.ladder_level(ind["drop_from_high_pct"])
        # scan diagnostics: prove the radar is sweeping even when it doesn't fire
        self.scans += 1
        min_score = self.dip_cfg.get("min_dip_score", 50)
        if level is not None and score < min_score:
            self.near_miss += 1
        if score > self.closest.get("score", 0):
            self.closest = {"asset": asset, "score": round(score, 1),
                            "drop": round(ind["drop_from_high_pct"], 2),
                            "need": min_score, "ts": time.time()}
        ind["dip_score"] = round(score, 1)
        ind["ladder_level"] = (["L1", "L2", "L3"][level] if level is not None else None)
        ind["dip_reasons"] = reasons

        # only buy deeper than (or equal first) last rung — the ladder
        if P["last_buy_level"] is not None and level is not None and level <= P["last_buy_level"]:
            # allow re-buy at same rung only if price recovered +1.5% then re-dipped (fresh dip)
            level = None

        if (level is not None and score >= self.dip_cfg.get("min_dip_score", 50)
                and self._can_trade(asset, "buy")):
            eq = self.wallet.equity(self.prices)
            asset_val = self.wallet.asset_value(asset, price)
            max_pos_usd = eq * self.cfg.get("max_position_pct", 0.45)
            room = max_pos_usd - asset_val
            ladder_frac = self.dip_cfg.get("ladder_cash_pct", [0.35, 0.45, 0.55])
            frac = ladder_frac[level] if level < len(ladder_frac) else 0.4
            buy_usd = min(self.wallet.cash * frac, room, self.wallet.cash * 0.95)
            # also respect total-invested cap
            max_inv = eq * self.cfg.get("max_total_invested_pct", 0.95)
            invested = eq - self.wallet.cash
            buy_usd = min(buy_usd, max(0, max_inv - invested))
            if buy_usd >= self.cfg.get("min_trade_usd", 5) and room > 0:
                tr = self.wallet.buy(asset, price, buy_usd, volatility_pct=vol,
                                     reason=f"PATH-A DIP-LADDER {['L1','L2','L3'][level]} "
                                            f"(score {score:.0f}): {'; '.join(reasons[:2])}",
                                     meta={"dip_score": round(score, 1), "level": level,
                                           "rsi": round(ind["rsi"], 1),
                                           "drop_pct": round(ind["drop_from_high_pct"], 2)})
                if tr:
                    self._record_trade(tr, asset, "buy")
                    P["last_buy_level"] = level
                    if not P["entry_time"] or qty == 0:
                        P["entry_time"] = time.time()
                        P["peak"] = price
                    return {"action": "buy", "reason": tr["reason"]}
            elif room <= 0:
                ind["dip_note"] = "position cap reached"
        return {"action": "hold", "score": round(score, 1)}

    def _can_trade(self, asset: str, side: str) -> bool:
        now = time.time()
        # cooldown
        if now - self.pos[asset]["last_trade_ts"] < self.cfg.get("cooldown_sec", 60):
            return False
        # throttle
        hour_ago = now - 3600
        recent = [t for t in self.trade_times if t > hour_ago]
        if len(recent) >= self.cfg.get("max_trades_per_hour", 12):
            return False
        return True

    def _record_trade(self, tr: dict, asset: str, side: str):
        tr["equity_after"] = round(self.wallet.equity(self.prices), 4)
        self.trades.append(tr)
        self.trade_times.append(time.time())
        self.pos[asset]["last_trade_ts"] = time.time()
        emoji = "🟢" if side == "buy" else "🔴"
        extra = f" PnL {tr.get('pnl', 0):+.2f} ({tr.get('pnl_pct', 0):+.2f}%)" if side == "sell" else ""
        self.log(f"{emoji} {tr['side']} {tr['qty']} {asset} @ ${tr['fill_price']} = ${tr['usd']:.2f} "
                 f"(fee ${tr['fee']:.3f}) | {tr['reason']}{extra}")
        self._append_csv(tr)
        # live mirror hook (snapshot + enqueue only — never blocks the tick)
        try:
            if getattr(self, "live", None) is not None:
                self.live.mirror_fill(tr, asset, side)
        except Exception as e:
            try:
                self.log(f"live mirror hook error: {e}", "error")
            except Exception:
                pass

    def _maybe_rotate(self, signals: dict):
        """PATH-C: every ~60 ticks compare tapes; free weak capital for strong dips."""
        if time.time() - self.last_rotation_check < 300 or len(self.assets) < 2:
            return
        self.last_rotation_check = time.time()
        if len([a for a in self.assets if a in self.indicators]) < 2:
            return
        m = {a: self.indicators.get(a, {}).get("mom20", 0) for a in self.assets}
        strong = max(m, key=m.get)
        weak = min(m, key=m.get)
        if m[strong] - m[weak] < 4.0:
            return
        wh = self.wallet.get(weak)
        if wh["qty"] > 0 and self.prices[weak] > 0:
            u = self.wallet.unrealized(weak, self.prices[weak])
            if u["pct"] < 1.5 and self.wallet.cash < self.cfg.get("min_trade_usd", 5) * 3:
                tr = self.wallet.sell(weak, self.prices[weak], fraction=0.5,
                                      reason=f"PATH-C ROTATION: {strong} tape +{m[strong]:.1f}% vs "
                                             f"{weak} {m[weak]:.1f}% — freeing capital for stronger tape")
                if tr:
                    self._record_trade(tr, weak, "sell")

    # ---------------- manual trades ----------------
    def manual_trade(self, asset: str, side: str, usd: float):
        with self.lock:
            if asset not in self.assets:
                return None, "unknown asset"
            price = self.prices.get(asset, 0)
            if price <= 0:
                return None, "no price yet"
            vol = self.indicators.get(asset, {}).get("volatility", 0.0)
            if side == "buy":
                tr = self.wallet.buy(asset, price, min(usd, self.wallet.cash),
                                     volatility_pct=vol, reason="MANUAL dashboard buy")
            else:
                h = self.wallet.get(asset)
                qty = min(h["qty"], usd / price) if usd else h["qty"]
                tr = self.wallet.sell(asset, price, qty=qty if usd else None,
                                      fraction=None if usd else 1.0,
                                      volatility_pct=vol, reason="MANUAL dashboard sell")
            if not tr:
                return None, "trade rejected (insufficient funds/holdings?)"
            self._record_trade(tr, asset, side)
            self._snapshot_equity()
            return tr, "ok"

    # ---------------- snapshots / stats ----------------
    def _snapshot_equity(self):
        eq = self.wallet.equity(self.prices)
        self.equity_curve.append({
            "t": time.time(), "time": now_iso(),
            "equity": round(eq, 4), "cash": round(self.wallet.cash, 4),
            "SOL_px": self.prices.get("SOL", 0),
            "ALT_px": self.prices.get(self.assets[1] if len(self.assets) > 1 else "SOL", 0),
            "SOL_qty": round(self.wallet.get("SOL")["qty"], 6),
            "ALT_qty": round(self.wallet.get(self.assets[1] if len(self.assets) > 1 else "SOL")["qty"], 6),
        })
        if len(self.equity_curve) > 3000:
            self.equity_curve = self.equity_curve[-3000:]
        # persist lightly every 12 ticks
        if self.tick_count % 12 == 0:
            try:
                with open(os.path.join(DATA, "equity.json"), "w") as f:
                    json.dump(self.equity_curve[-1000:], f)
            except Exception:
                pass

    def _append_csv(self, tr: dict):
        p = os.path.join(DATA, "trades.csv")
        new = not os.path.exists(p)
        try:
            with open(p, "a", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["id", "time", "asset", "side", "qty",
                                                 "price", "fill_price", "usd", "fee",
                                                 "slippage_usd", "pnl", "pnl_pct",
                                                 "equity_after", "reason"])
                if new:
                    w.writeheader()
                w.writerow({k: tr.get(k, "") for k in
                            ["id", "asset", "side", "qty", "price", "fill_price", "usd",
                             "fee", "slippage_usd", "pnl", "pnl_pct", "equity_after", "reason"]}
                           | {"time": now_iso()})
        except Exception:
            pass

    def stats(self) -> dict:
        sells = [t for t in self.trades if t["side"] == "SELL"]
        wins = [t for t in sells if (t.get("pnl") or 0) > 0]
        losses = [t for t in sells if (t.get("pnl") or 0) <= 0]
        eq = self.wallet.equity(self.prices)
        curve = [p["equity"] for p in self.equity_curve]
        peak, maxdd = curve[0] if curve else eq, 0.0
        for v in curve:
            peak = max(peak, v)
            maxdd = max(maxdd, (peak - v) / peak * 100 if peak else 0)
        return {
            "mode": self.mode,
            "running": self.running and not self.halted,
            "halted": self.halted, "halt_reason": self.halt_reason,
            "ticks": self.tick_count,
            "uptime_min": round((time.time() - self.start_ts) / 60, 1),
            "total_trades": len(self.trades),
            "sells": len(sells),
            "wins": len(wins), "losses": len(losses),
            "win_rate": round(len(wins) / len(sells) * 100, 1) if sells else 0.0,
            "live": self.live.is_live_money() if getattr(self, "live", None) else False,
            "venue": "solana-mainnet",
            "realized_pnl": round(sum(t.get("pnl", 0) or 0 for t in sells), 4),
            "gross_won": round(sum(t.get("pnl", 0) or 0 for t in wins), 4),
            "gross_lost": round(sum(t.get("pnl", 0) or 0 for t in losses), 4),
            "fees_paid": round(self.wallet.fees_paid, 4),
            "slippage_paid": round(self.wallet.slippage_paid, 4),
            "max_drawdown_pct": round(maxdd, 2),
            "return_pct": round((eq / self.wallet.starting_cash - 1) * 100, 3),
            "scans": self.scans,
            "near_miss": self.near_miss,
            "closest": self.closest,
        }

    def state(self) -> dict:
        with self.lock:
            snap = self.wallet.snapshot(self.prices)
            inds = {}
            for a in self.assets:
                d = dict(self.indicators.get(a, {}))
                bb = d.pop("bollinger", None)
                if bb:
                    d["bb_pct_b"] = round(bb.get("percent_b", 0.5), 3)
                for k in ("price", "rsi", "drop_from_high_pct", "rise_from_low_pct",
                          "mom10", "mom20", "volatility", "dip_score"):
                    if k in d and isinstance(d[k], float):
                        d[k] = round(d[k], 4 if k == "price" else 2)
                d["position"] = {
                    "qty": self.wallet.get(a)["qty"],
                    "avg_entry": round(self.wallet.get(a)["avg_entry"], 6),
                    "peak": round(self.pos[a]["peak"], 6),
                    "sold_rungs": self.pos[a]["sold_rungs"],
                }
                inds[a] = d
            return {
                "stats": self.stats(), "wallet": snap, "prices": self.prices,
                "price_source": self.feed.source, "feed_live": self.feed.live, "feed_errors": self.feed.errors, "indicators": inds,
                "trades": self.trades[-40:][::-1],
                "equity_curve": self.equity_curve[-300:],
                "price_tails": {a: [round(x, 6) for x in list(self.history[a])[-120:]]
                                for a in self.assets},
                "logs": list(self.logs)[-30:][::-1],
                "preset": self.preset_name,
                "presets": {k: v.get("description", "") for k, v in self.cfg.get("presets", {}).items()},
                "live_params": {
                    "dip_threshold_l1": self.dip_cfg.get("dip_threshold_l1"),
                    "dip_threshold_l2": self.dip_cfg.get("dip_threshold_l2"),
                    "dip_threshold_l3": self.dip_cfg.get("dip_threshold_l3"),
                    "min_dip_score": self.dip_cfg.get("min_dip_score"),
                    "stop_loss_pct": self.climb_cfg.get("stop_loss_pct"),
                    "trailing_stop_pct": self.climb_cfg.get("trailing_stop_pct"),
                    "trailing_activation_pct": self.climb_cfg.get("trailing_activation_pct"),
                    "rsi_overbought": self.climb_cfg.get("rsi_overbought"),
                    "min_trade_usd": self.cfg.get("min_trade_usd"),
                    "max_position_pct": self.cfg.get("max_position_pct"),
                    "cooldown_sec": self.cfg.get("cooldown_sec"),
                    "fee_rate": self.wallet.fee_rate,
                    "slippage_rate": self.wallet.slippage_rate,
                },
                "solana_live": self.live.status() if getattr(self, "live", None) else {"available": False},
                "config_note": "SIMULATION — paper money, live prices, real fee+slippage modelling",
            }

    # ---------------- controls ----------------
    def reset(self, starting_cash: float = None):
        with self.lock:
            cash = starting_cash or self.cfg.get("starting_cash", 100.0)
            self.wallet.reset(cash)
            self.trades = []
            self.equity_curve = []
            self.trade_times = deque(maxlen=100)
            self.pos = {a: {"sold_rungs": [], "peak": 0.0, "entry_time": 0.0,
                            "last_trade_ts": 0.0, "last_buy_level": None} for a in self.assets}
            self.peak_equity = cash
            self.day_start_equity = cash
            self.halted = False
            self.halt_reason = ""
            self.tick_count = 0
            self.start_ts = time.time()
            self.scans = 0
            self.near_miss = 0
            self.closest = {"asset": "—", "score": 0.0, "drop": 0.0,
                            "need": 0.0, "ts": 0.0}
            for p in ("trades.csv", "equity.json"):
                try:
                    os.remove(os.path.join(DATA, p))
                except OSError:
                    pass
            self._snapshot_equity()
            self.log(f"Simulation RESET — fresh ${cash:.2f} paper bank")

    # ---------------- backtest ----------------
    def backtest(self, days: int = 30) -> dict:
        """Replay past hourly candles through the same strategy on a copy wallet."""
        days = max(1, min(90, int(days)))
        limit = min(days * 24 + 5, 1000)
        kl = {a: self.feed.get_klines(a, "1h", limit) for a in self.assets}
        if any(not kl.get(a) for a in self.assets):  # Binance blocked? fill gaps from CoinGecko
            for a in self.assets:
                if not kl.get(a):
                    kl[a] = self.feed.get_history_coingecko(a, days)
        if any(not kl.get(a) for a in self.assets):
            return {"ok": False, "error": "history unavailable (offline?)"}
        n = min(len(kl[a]) for a in self.assets)
        kl = {a: kl[a][-n:] for a in self.assets}
        sim = PaperWallet(self.wallet.starting_cash, self.wallet.fee_rate, self.wallet.slippage_rate)
        strat = DipClimbStrategy(self.dip_cfg, self.climb_cfg)
        hists = {a: [] for a in self.assets}
        pos = {a: {"sold_rungs": [], "peak": 0.0} for a in self.assets}
        curve, bt_trades, peak, maxdd = [], [], sim.starting_cash, 0.0
        wins = losses = 0
        for i in range(n):
            px = {a: kl[a][i] for a in self.assets}
            for a in self.assets:
                hists[a].append(px[a])
            for a in self.assets:
                if len(hists[a]) < 35:
                    continue
                ind = strat.snapshot(hists[a])
                vol = ind["volatility"]
                h = sim.get(a)
                if h["qty"] > 0:
                    pos[a]["peak"] = max(pos[a]["peak"], px[a])
                    sig = strat.exit_signal(ind, h["avg_entry"], pos[a]["peak"], 9999, pos[a]["sold_rungs"])
                    if sig:
                        tr = sim.sell(a, px[a], fraction=sig["fraction"], volatility_pct=vol,
                                      reason=sig["reason"])
                        if tr:
                            bt_trades.append(tr | {"step": i})
                            if (tr.get("pnl") or 0) > 0:
                                wins += 1
                            else:
                                losses += 1
                            if sig["rung"] in (0, 1, 2):
                                pos[a]["sold_rungs"].append(sig["rung"])
                            if sim.get(a)["qty"] <= 0:
                                pos[a] = {"sold_rungs": [], "peak": 0.0}
                else:
                    pos[a] = {"sold_rungs": [], "peak": 0.0}
                score, _ = strat.dip_score(ind)
                level = strat.ladder_level(ind["drop_from_high_pct"])
                if level is not None and score >= self.dip_cfg.get("min_dip_score", 50):
                    eq = sim.equity(px)
                    room = eq * self.cfg.get("max_position_pct", 0.45) - sim.asset_value(a, px[a])
                    fracs = self.dip_cfg.get("ladder_cash_pct", [0.35, 0.45, 0.55])
                    amt = min(sim.cash * fracs[level], room)
                    if amt >= self.cfg.get("min_trade_usd", 5) and room > 0:
                        tr = sim.buy(a, px[a], amt, volatility_pct=vol, reason=f"BT L{level+1} score {score:.0f}")
                        if tr:
                            bt_trades.append(tr | {"step": i})
                            pos[a]["peak"] = px[a]
            eq = sim.equity(px)
            peak = max(peak, eq)
            maxdd = max(maxdd, (peak - eq) / peak * 100 if peak else 0)
            curve.append({"step": i, "equity": round(eq, 2)})
        eq = sim.equity({a: kl[a][-1] for a in self.assets})
        return {"ok": True, "days": days, "candles": n, "preset": self.preset_name,
                "start": sim.starting_cash, "end_equity": round(eq, 2),
                "return_pct": round((eq / sim.starting_cash - 1) * 100, 2),
                "trades": len(bt_trades), "wins": wins, "losses": losses,
                "win_rate": round(wins / (wins + losses) * 100, 1) if wins + losses else 0,
                "max_drawdown_pct": round(maxdd, 2),
                "fees": round(sim.fees_paid, 2),
                "curve": curve[::max(1, len(curve) // 200)],
                "last_trades": bt_trades[-15:][::-1]}
