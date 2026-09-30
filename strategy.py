"""Dip-buy / climb-sell strategy ('buy the dip, sell the climb').

PATH-A  DIP LADDER   — scale into dips in 3 rungs (L1/L2/L3) off the rolling high,
                       confirmed by RSI + Bollinger %B + reversal tape.
PATH-B  CLIMB LADDER — scale out of climbs in 3 take-profit rungs + trailing stop
                       + RSI-overbought + stop-loss.
PATH-C  ROTATION     — handled in bot.py: favour the stronger tape when both fire.
"""

from __future__ import annotations

import indicators as I


class DipClimbStrategy:
    def __init__(self, dip_cfg: dict, climb_cfg: dict):
        self.dip = dip_cfg
        self.climb = climb_cfg

    # ---------------- indicators snapshot ----------------
    def snapshot(self, closes: list[float]) -> dict:
        price = closes[-1]
        lb = self.dip.get("lookback_ticks", 24)
        hi = I.rolling_high(closes, lb) or price
        lo = I.rolling_low(closes, lb) or price
        rsi = I.rsi(closes, self.dip.get("rsi_period", 14))
        bb = I.bollinger(closes, self.dip.get("bollinger_period", 20),
                         self.dip.get("bollinger_std", 2.0))
        mom10 = I.momentum_pct(closes, 10)
        mom20 = I.momentum_pct(closes, 20)
        vol = I.short_volatility(closes, 10)
        ups, downs = I.consecutive_direction(closes, 4)
        macd = I.macd(closes)
        return {
            "price": price,
            "high_lb": hi, "low_lb": lo,
            "drop_from_high_pct": I.pct_change(price, hi) * -1,  # positive = dipped
            "rise_from_low_pct": I.pct_change(price, lo),
            "rsi": rsi if rsi is not None else 50.0,
            "bollinger": bb or {"mid": price, "upper": price, "lower": price,
                                "percent_b": 0.5, "bandwidth": 0, "std": 0},
            "mom10": mom10 or 0.0, "mom20": mom20 or 0.0,
            "volatility": vol, "ups": ups, "downs": downs,
            "macd_hist": macd["hist"] if macd else 0.0,
            "sma20": I.sma(closes, 20) or price,
        }

    # ---------------- PATH-A: dip score 0-100 ----------------
    def dip_score(self, ind: dict) -> tuple[float, list]:
        reasons = []
        score = 0.0
        drop = ind["drop_from_high_pct"]

        # 1) depth of dip: 0-40 pts scaled 0..6%+
        depth_pts = min(40.0, max(0.0, drop) / 6.0 * 40.0)
        score += depth_pts
        if drop >= self.dip.get("dip_threshold_l3", 5.0):
            reasons.append(f"deep dip -{drop:.2f}% from {self.dip.get('lookback_ticks', 24)}-tick high (L3 zone)")
        elif drop >= self.dip.get("dip_threshold_l2", 3.0):
            reasons.append(f"dip -{drop:.2f}% from high (L2 zone)")
        elif drop >= self.dip.get("dip_threshold_l1", 1.5):
            reasons.append(f"dip -{drop:.2f}% from high (L1 zone)")

        # 2) RSI oversold: 0-25 pts
        rsi = ind["rsi"]
        if rsi < 28:
            score += 25
            reasons.append(f"RSI {rsi:.1f} deeply oversold")
        elif rsi < 35:
            score += 20
            reasons.append(f"RSI {rsi:.1f} oversold")
        elif rsi < 40:
            score += 15
            reasons.append(f"RSI {rsi:.1f} soft")
        elif rsi < 45:
            score += 10
        elif rsi < 50:
            score += 5
        elif rsi > 65:
            score -= 15
            reasons.append(f"RSI {rsi:.1f} too hot — skip dip-buy")

        # 3) Bollinger %B: 0-20 pts
        pb = ind["bollinger"]["percent_b"]
        if pb < 0:
            score += 20
            reasons.append("under lower Bollinger band (stretched)")
        elif pb < 0.2:
            score += 15
            reasons.append("at lower Bollinger band")
        elif pb < 0.4:
            score += 8
        elif pb > 0.9:
            score -= 10

        # 4) reversal tape: +10 if sellers exhausting (down streak then uptick)
        if ind["downs"] >= 2 and ind["ups"] >= 1:
            score += 10
            reasons.append("reversal tape: sellers exhausting, buyers stepping in")
        elif ind["ups"] >= 1 and drop > 1.0:
            score += 5

        # 5) falling-knife guard: violent flush = wait, don't catch.
        # A flat -25 pts was NOT always enough to keep a violent flush below
        # min_dip_score (P1 finding). Scale the penalty with the severity of
        # the flush so a -20% knife can never score as a buy.
        knife = self.dip.get("falling_knife_guard_pct", 8.0)
        if ind["mom10"] is not None and ind["mom10"] < -knife:
            severity = min(3.0, abs(ind["mom10"]) / knife)  # 1.0 at the guard, 3.0 at 3x
            penalty = 25.0 * severity
            score -= penalty
            reasons.append(f"FALLING KNIFE guard: {ind['mom10']:.1f}% in 10 ticks "
                           f"(-{penalty:.0f} pts) — standing aside")

        # 6) MACD histogram turning up adds conviction
        if ind["macd_hist"] > 0 and drop > 1.0:
            score += 5
            reasons.append("MACD momentum turning up")

        return max(0.0, min(100.0, score)), reasons

    def ladder_level(self, drop_pct: float) -> int | None:
        """0/1/2 for L1/L2/L3, else None."""
        if drop_pct >= self.dip.get("dip_threshold_l3", 5.0):
            return 2
        if drop_pct >= self.dip.get("dip_threshold_l2", 3.0):
            return 1
        if drop_pct >= self.dip.get("dip_threshold_l1", 1.5):
            return 0
        return None

    # ---------------- PATH-B: climb / exit ----------------
    def exit_signal(self, ind: dict, avg_entry: float, peak: float,
                    hold_secs: float, sold_rungs: list) -> dict | None:
        """Returns {fraction, reason, rung} or None."""
        if avg_entry <= 0:
            return None
        price = ind["price"]
        profit = (price / avg_entry - 1) * 100
        rungs = self.climb.get("take_profit_ladder", [3, 6, 10])
        fracs = self.climb.get("sell_fraction_ladder", [0.33, 0.34, 0.34])

        # 1) STOP-LOSS always first
        if profit <= -abs(self.climb.get("stop_loss_pct", 8.0)):
            return {"fraction": 1.0, "reason": f"STOP-LOSS at {profit:.2f}%", "rung": -1}

        # 2) TRAILING STOP once in profit
        if (profit >= self.climb.get("trailing_activation_pct", 2.5) and peak > 0):
            trail = (price / peak - 1) * 100
            if trail <= -abs(self.climb.get("trailing_stop_pct", 2.0)):
                return {"fraction": 1.0,
                        "reason": f"TRAILING-STOP: gave back {-trail:.2f}% from peak, banking +{profit:.2f}%",
                        "rung": 99}

        # 3) TAKE-PROFIT ladder rungs
        for i, target in enumerate(rungs):
            if profit >= target and i not in sold_rungs:
                tag = ["TP1", "TP2", "TP3"][i] if i < 3 else f"TP{i+1}"
                return {"fraction": fracs[i] if i < len(fracs) else 0.33,
                        "reason": f"{tag} CLIMB-SELL: +{profit:.2f}% >= +{target}% target",
                        "rung": i}

        # 4) RSI overbought + profit -> trim the climb
        if (ind["rsi"] >= self.climb.get("rsi_overbought", 70)
                and profit >= self.climb.get("min_profit_to_sell", 1.0)):
            return {"fraction": 0.5,
                    "reason": f"RSI {ind['rsi']:.1f} overbought — trimming climb at +{profit:.2f}%",
                    "rung": 50}

        # 5) Upper-band stretch + profit -> trim
        if (ind["bollinger"]["percent_b"] > 1.0
                and profit >= self.climb.get("min_profit_to_sell", 1.0)):
            return {"fraction": 0.33,
                    "reason": f"above upper Bollinger band — trimming climb at +{profit:.2f}%",
                    "rung": 51}

        return None
