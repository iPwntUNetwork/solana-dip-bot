"""Phase-5 P1 hardening tests: falling-knife scaling + paper/live parity."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from strategy import DipClimbStrategy

REPO = Path(__file__).resolve().parent.parent

DIP_CFG = {
    "lookback_ticks": 24, "dip_threshold_l1": 1.5, "dip_threshold_l2": 3.0,
    "dip_threshold_l3": 5.0, "ladder_cash_pct": [0.45, 0.55, 0.65],
    "rsi_period": 14, "min_dip_score": 50, "bollinger_period": 20,
    "bollinger_std": 2.0, "falling_knife_guard_pct": 8.0,
}
CLIMB_CFG = {
    "take_profit_ladder": [3.0, 6.0, 10.0], "sell_fraction_ladder": [0.33, 0.34, 0.34],
    "trailing_stop_pct": 2.0, "trailing_activation_pct": 2.5, "stop_loss_pct": 8.0,
    "rsi_overbought": 70, "min_profit_to_sell": 1.0,
}
MIN_DIP_SCORE = 50.0


def _knife_score(mom10_pct: float) -> float:
    """Score a synthetic snapshot whose 10-tick momentum is mom10_pct."""
    s = DipClimbStrategy(DIP_CFG, CLIMB_CFG)
    # build closes so that mom10 == mom10_pct and there is a dip from the high
    base = 100.0
    closes = [base] * 20
    target = base * (1 + mom10_pct / 100.0)
    # 10 ticks from base to target
    for i in range(1, 11):
        closes.append(base + (target - base) * i / 10.0)
    snap = s.snapshot(closes)
    score, _ = s.dip_score(snap)
    return score


def test_falling_knife_scales_with_severity():
    """A violent flush must score strictly lower than a mild one."""
    mild = _knife_score(-9.0)     # just past the 8% guard
    severe = _knife_score(-24.0)  # 3x the guard
    assert severe < mild


def test_violent_flush_cannot_reach_buy_threshold():
    """A -24% knife must stay below min_dip_score (50)."""
    assert _knife_score(-24.0) < MIN_DIP_SCORE


def test_parity_check_script_passes():
    """The paper-vs-live parity script must report 0 divergences."""
    r = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "parity_check.py"),
         "--candles", "1500", "--seed", "3"],
        capture_output=True, text=True, cwd=str(REPO), timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PARITY OK" in r.stdout
