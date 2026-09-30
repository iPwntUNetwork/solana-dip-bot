"""Paper (simulation) wallet with realistic fees + slippage.

Every simulated fill mirrors what a live trade would cost:
  * taker fee on both sides
  * slippage against the trader on both sides (base rate, increased
    automatically in volatile tapes)
so paper PnL ~= live PnL for the same fills.

Price precision is 10 decimals so tiny-priced tokens like SHIB/PEPE
(e.g. $0.0000044) are recorded accurately instead of rounding to $0.00.
"""

from __future__ import annotations
import time
import uuid
from typing import Dict, Optional

PX_DECIMALS = 10  # micro-cap safe


class PaperWallet:
    def __init__(self, starting_cash: float = 100.0,
                 fee_rate: float = 0.001, slippage_rate: float = 0.0008):
        self.starting_cash = float(starting_cash)
        self.cash = float(starting_cash)
        self.fee_rate = float(fee_rate)
        self.slippage_rate = float(slippage_rate)
        self.holdings: Dict[str, dict] = {}   # asset -> {qty, avg_entry, realized_pnl, fees_paid}
        self.fees_paid = 0.0
        self.slippage_paid = 0.0
        self.trade_seq = 0

    # ---------- helpers ----------
    def get(self, asset: str) -> dict:
        return self.holdings.get(asset, {"qty": 0.0, "avg_entry": 0.0,
                                        "realized_pnl": 0.0, "fees_paid": 0.0})

    def asset_value(self, asset: str, price: float) -> float:
        return self.get(asset)["qty"] * price

    def equity(self, prices: Dict[str, float]) -> float:
        eq = self.cash
        for a, h in self.holdings.items():
            eq += h["qty"] * prices.get(a, 0.0)
        return eq

    def invested_pct(self, prices: Dict[str, float]) -> float:
        eq = self.equity(prices)
        if eq <= 0:
            return 0.0
        return (eq - self.cash) / eq * 100.0

    # ---------- execution ----------
    def buy(self, asset: str, price: float, usd_amount: float,
            volatility_pct: float = 0.0, reason: str = "", meta: dict = None) -> Optional[dict]:
        usd_amount = min(float(usd_amount), self.cash)
        if usd_amount <= 0 or price <= 0:
            return None
        # volatility-adjusted slippage (fast markets fill worse — like real life)
        slip = self.slippage_rate + min(0.004, max(0.0, volatility_pct) / 100.0 * 0.15)
        eff_price = price * (1 + slip)
        fee = usd_amount * self.fee_rate
        net = usd_amount - fee
        qty = net / eff_price
        if qty <= 0:
            return None
        h = self.holdings.get(asset, {"qty": 0.0, "avg_entry": 0.0,
                                      "realized_pnl": 0.0, "fees_paid": 0.0})
        new_qty = h["qty"] + qty
        # volume-weighted average entry on net cost basis
        h["avg_entry"] = (h["avg_entry"] * h["qty"] + eff_price * qty) / new_qty
        h["qty"] = new_qty
        h["fees_paid"] = h.get("fees_paid", 0.0) + fee
        self.holdings[asset] = h
        self.cash -= usd_amount
        self.fees_paid += fee
        self.slippage_paid += (eff_price - price) * qty
        self.trade_seq += 1
        return {
            "id": f"T{self.trade_seq:04d}-{uuid.uuid4().hex[:4]}",
            "ts": time.time(), "asset": asset, "side": "BUY",
            "qty": round(qty, 6), "price": round(price, PX_DECIMALS),
            "fill_price": round(eff_price, PX_DECIMALS), "usd": round(usd_amount, 4),
            "fee": round(fee, 4), "slippage_usd": round((eff_price - price) * qty, 4),
            "reason": reason, "meta": meta or {},
        }

    def sell(self, asset: str, price: float, qty: float = None,
             fraction: float = None, volatility_pct: float = 0.0,
             reason: str = "", meta: dict = None) -> Optional[dict]:
        h = self.holdings.get(asset)
        if not h or h["qty"] <= 0 or price <= 0:
            return None
        if fraction is not None:
            qty = h["qty"] * float(fraction)
        qty = min(float(qty or 0), h["qty"])
        if qty <= 0:
            return None
        # dust guard: if remainder would be < $0.50 of value, sell all
        if (h["qty"] - qty) * price < 0.50:
            qty = h["qty"]
        slip = self.slippage_rate + min(0.004, max(0.0, volatility_pct) / 100.0 * 0.15)
        eff_price = price * (1 - slip)
        gross = qty * eff_price
        fee = gross * self.fee_rate
        net = gross - fee
        cost_basis = qty * h["avg_entry"]
        pnl = net - cost_basis
        pnl_pct = (eff_price / h["avg_entry"] - 1) * 100 if h["avg_entry"] else 0.0
        h["qty"] -= qty
        h["realized_pnl"] = h.get("realized_pnl", 0.0) + pnl
        h["fees_paid"] = h.get("fees_paid", 0.0) + fee
        if h["qty"] < 1e-9:
            h["qty"] = 0.0
        self.cash += net
        self.fees_paid += fee
        self.slippage_paid += (price - eff_price) * qty
        self.trade_seq += 1
        return {
            "id": f"T{self.trade_seq:04d}-{uuid.uuid4().hex[:4]}",
            "ts": time.time(), "asset": asset, "side": "SELL",
            "qty": round(qty, 6), "price": round(price, PX_DECIMALS),
            "fill_price": round(eff_price, PX_DECIMALS), "usd": round(net, 4),
            "fee": round(fee, 4), "slippage_usd": round((price - eff_price) * qty, 4),
            "pnl": round(pnl, 4), "pnl_pct": round(pnl_pct, 3),
            "reason": reason, "meta": meta or {},
        }

    # ---------- state ----------
    def unrealized(self, asset: str, price: float) -> dict:
        h = self.get(asset)
        if h["qty"] <= 0:
            return {"usd": 0.0, "pct": 0.0}
        # mark-to-market net of estimated exit fee+slippage (honest paper PnL)
        slip = self.slippage_rate
        eff = price * (1 - slip)
        gross = h["qty"] * eff
        net = gross * (1 - self.fee_rate)
        cost = h["qty"] * h["avg_entry"]
        return {"usd": net - cost,
                "pct": (eff * (1 - self.fee_rate) / h["avg_entry"] - 1) * 100
                if h["avg_entry"] else 0.0}

    def snapshot(self, prices: Dict[str, float]) -> dict:
        pos = {}
        for a in prices:
            h = self.get(a)
            u = self.unrealized(a, prices[a])
            pos[a] = {"qty": round(h["qty"], 6),
                      "avg_entry": round(h["avg_entry"], PX_DECIMALS),
                      "value": round(h["qty"] * prices[a], 4),
                      "unrealized_usd": round(u["usd"], 4),
                      "unrealized_pct": round(u["pct"], 3),
                      "realized_pnl": round(h.get("realized_pnl", 0.0), 4)}
        eq = self.equity(prices)
        return {
            "cash": round(self.cash, 4),
            "equity": round(eq, 4),
            "total_return_pct": round((eq / self.starting_cash - 1) * 100, 3)
            if self.starting_cash else 0.0,
            "fees_paid": round(self.fees_paid, 4),
            "slippage_paid": round(self.slippage_paid, 4),
            "positions": pos,
        }

    def reset(self, starting_cash: float = None):
        if starting_cash is not None:
            self.starting_cash = float(starting_cash)
        self.cash = float(self.starting_cash)
        self.holdings = {}
        self.fees_paid = 0.0
        self.slippage_paid = 0.0
        self.trade_seq = 0

    # ---------- persistence ----------
    def to_dict(self) -> dict:
        return {"starting_cash": self.starting_cash, "cash": self.cash,
                "fee_rate": self.fee_rate, "slippage_rate": self.slippage_rate,
                "holdings": self.holdings, "fees_paid": self.fees_paid,
                "slippage_paid": self.slippage_paid, "trade_seq": self.trade_seq}

    def from_dict(self, d: dict):
        d = d or {}
        self.starting_cash = float(d.get("starting_cash", 100.0))
        self.cash = float(d.get("cash", self.starting_cash))
        self.fee_rate = float(d.get("fee_rate", self.fee_rate))
        self.slippage_rate = float(d.get("slippage_rate", self.slippage_rate))
        self.holdings = d.get("holdings", {}) or {}
        self.fees_paid = float(d.get("fees_paid", 0.0))
        self.slippage_paid = float(d.get("slippage_paid", 0.0))
        self.trade_seq = int(d.get("trade_seq", 0))
