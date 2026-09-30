"""Shared pytest fixtures + path setup.

The bot modules import each other by bare name (``import indicators as I``),
so the repository root must be importable. We also isolate every test from the
real ``data/`` directory so a test run can never touch live state.
"""

from __future__ import annotations

import os
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


@pytest.fixture()
def tmp_data_dir(tmp_path, monkeypatch):
    """Point every module's DATA dir at a throwaway tmp dir."""
    d = tmp_path / "data"
    d.mkdir()
    for mod_name in ("bot", "live_solana", "price_feed", "app"):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "DATA"):
            monkeypatch.setattr(mod, "DATA", str(d), raising=False)
    return str(d)


@pytest.fixture()
def dip_cfg():
    return {
        "lookback_ticks": 24,
        "dip_threshold_l1": 1.5,
        "dip_threshold_l2": 3.0,
        "dip_threshold_l3": 5.0,
        "ladder_cash_pct": [0.45, 0.55, 0.65],
        "rsi_period": 14,
        "min_dip_score": 50,
        "bollinger_period": 20,
        "bollinger_std": 2.0,
        "falling_knife_guard_pct": 8.0,
    }


@pytest.fixture()
def climb_cfg():
    return {
        "take_profit_ladder": [3.0, 6.0, 10.0],
        "sell_fraction_ladder": [0.33, 0.34, 0.34],
        "trailing_stop_pct": 2.0,
        "trailing_activation_pct": 2.5,
        "stop_loss_pct": 8.0,
        "rsi_overbought": 70,
        "min_profit_to_sell": 1.0,
    }
