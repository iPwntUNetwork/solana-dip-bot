"""Unit tests for the dip-buy / climb-sell strategy signal logic."""

from __future__ import annotations

from strategy import DipClimbStrategy


def _strat(dip_cfg, climb_cfg):
    return DipClimbStrategy(dip_cfg, climb_cfg)


def test_snapshot_has_expected_keys(dip_cfg, climb_cfg):
    s = _strat(dip_cfg, climb_cfg)
    closes = [100.0 + (i % 5) for i in range(60)]
    snap = s.snapshot(closes)
    for k in ("price", "high_lb", "low_lb", "drop_from_high_pct",
              "rise_from_low_pct", "rsi", "bollinger", "mom10", "mom20",
              "volatility", "ups", "downs", "macd_hist", "sma20"):
        assert k in snap
    assert snap["price"] == closes[-1]


def test_drop_from_high_is_positive_on_a_dip(dip_cfg, climb_cfg):
    s = _strat(dip_cfg, climb_cfg)
    # rise then a sharp drop -> positive drop_from_high_pct
    closes = [100.0] * 20 + [90.0]
    snap = s.snapshot(closes)
    assert snap["drop_from_high_pct"] > 0


def test_ladder_level_thresholds(dip_cfg, climb_cfg):
    s = _strat(dip_cfg, climb_cfg)
    assert s.ladder_level(0.5) is None
    assert s.ladder_level(1.5) == 0   # L1
    assert s.ladder_level(3.0) == 1   # L2
    assert s.ladder_level(5.0) == 2   # L3
    assert s.ladder_level(9.9) == 2


def test_dip_score_bounds_and_reasons(dip_cfg, climb_cfg):
    s = _strat(dip_cfg, climb_cfg)
    closes = [100.0] * 20 + [88.0]
    snap = s.snapshot(closes)
    score, reasons = s.dip_score(snap)
    assert 0.0 <= score <= 100.0
    assert isinstance(reasons, list)


def test_falling_knife_guard_fires(dip_cfg, climb_cfg):
    s = _strat(dip_cfg, climb_cfg)
    # violent flush: -22% over 10 ticks should trip the guard
    closes = [100.0] * 20 + [100.0 - i * 2 for i in range(1, 12)]
    snap = s.snapshot(closes)
    score, reasons = s.dip_score(snap)
    assert any("FALLING KNIFE" in r for r in reasons)
    assert 0.0 <= score <= 100.0
    # NOTE: the guard subtracts a flat 25 pts, which is NOT always enough to
    # keep a violent flush below min_dip_score (see docs/audit-report.html).
    # Strengthening this is tracked as a Phase-5 finding.


def test_exit_signal_stop_loss_first(dip_cfg, climb_cfg):
    s = _strat(dip_cfg, climb_cfg)
    ind = {"price": 90.0, "rsi": 50.0, "bollinger": {"percent_b": 0.5}}
    sig = s.exit_signal(ind, avg_entry=100.0, peak=100.0,
                        hold_secs=10, sold_rungs=[])
    assert sig is not None
    assert sig["rung"] == -1
    assert sig["fraction"] == 1.0
    assert "STOP-LOSS" in sig["reason"]


def test_exit_signal_take_profit_rungs(dip_cfg, climb_cfg):
    s = _strat(dip_cfg, climb_cfg)
    ind = {"price": 103.5, "rsi": 50.0, "bollinger": {"percent_b": 0.5}}
    sig = s.exit_signal(ind, avg_entry=100.0, peak=103.5,
                        hold_secs=10, sold_rungs=[])
    assert sig is not None and sig["rung"] == 0
    assert "TP1" in sig["reason"]


def test_exit_signal_trailing_stop(dip_cfg, climb_cfg):
    s = _strat(dip_cfg, climb_cfg)
    # in profit (+3%), but gave back > trailing_stop_pct from peak
    ind = {"price": 103.0, "rsi": 50.0, "bollinger": {"percent_b": 0.5}}
    sig = s.exit_signal(ind, avg_entry=100.0, peak=106.0,
                        hold_secs=10, sold_rungs=[])
    assert sig is not None and sig["rung"] == 99
    assert "TRAILING-STOP" in sig["reason"]


def test_exit_signal_none_when_flat(dip_cfg, climb_cfg):
    s = _strat(dip_cfg, climb_cfg)
    ind = {"price": 100.2, "rsi": 50.0, "bollinger": {"percent_b": 0.5}}
    assert s.exit_signal(ind, avg_entry=100.0, peak=100.2,
                         hold_secs=10, sold_rungs=[]) is None


def test_exit_signal_zero_entry_guard(dip_cfg, climb_cfg):
    s = _strat(dip_cfg, climb_cfg)
    ind = {"price": 100.0, "rsi": 50.0, "bollinger": {"percent_b": 0.5}}
    assert s.exit_signal(ind, avg_entry=0.0, peak=0.0,
                         hold_secs=0, sold_rungs=[]) is None


def test_sold_rungs_are_not_re_sold(dip_cfg, climb_cfg):
    s = _strat(dip_cfg, climb_cfg)
    ind = {"price": 103.5, "rsi": 50.0, "bollinger": {"percent_b": 0.5}}
    sig = s.exit_signal(ind, avg_entry=100.0, peak=103.5,
                        hold_secs=10, sold_rungs=[0])
    # TP1 already sold -> should not fire TP1 again
    assert sig is None or sig["rung"] != 0
