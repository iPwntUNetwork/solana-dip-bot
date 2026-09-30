"""Unit tests for paper-wallet accounting (fees, slippage, PnL, persistence)."""

from __future__ import annotations

import math

from paper_wallet import PaperWallet


def test_buy_applies_fee_and_slippage():
    w = PaperWallet(starting_cash=100.0, fee_rate=0.001, slippage_rate=0.0008)
    tr = w.buy("SOL", price=100.0, usd_amount=50.0)
    assert tr is not None
    # cash reduced by the full notional
    assert math.isclose(w.cash, 50.0, rel_tol=1e-9)
    # fill price is worse than the reference (slippage against the trader)
    assert tr["fill_price"] > 100.0
    # fee charged on the notional
    assert math.isclose(tr["fee"], 50.0 * 0.001, rel_tol=1e-9)
    # qty is net-of-fee / effective price
    assert math.isclose(tr["qty"], (50.0 - tr["fee"]) / tr["fill_price"], rel_tol=1e-6)


def test_buy_cannot_exceed_cash():
    w = PaperWallet(starting_cash=10.0)
    tr = w.buy("SOL", price=100.0, usd_amount=999.0)
    assert tr is not None
    assert w.cash >= -1e-9
    assert math.isclose(w.cash, 0.0, abs_tol=1e-9)


def test_buy_rejects_bad_inputs():
    w = PaperWallet(starting_cash=100.0)
    assert w.buy("SOL", price=0.0, usd_amount=10.0) is None
    assert w.buy("SOL", price=100.0, usd_amount=0.0) is None


def test_avg_entry_is_volume_weighted():
    w = PaperWallet(starting_cash=1000.0, fee_rate=0.0, slippage_rate=0.0)
    w.buy("SOL", price=100.0, usd_amount=100.0)   # 1.0 SOL
    w.buy("SOL", price=200.0, usd_amount=100.0)   # 0.5 SOL
    h = w.get("SOL")
    # qty-weighted average entry: (100*1.0 + 200*0.5) / 1.5 = 133.33
    assert math.isclose(h["avg_entry"], 200.0 / 1.5, rel_tol=1e-6)


def test_sell_realizes_pnl_and_returns_cash():
    w = PaperWallet(starting_cash=100.0, fee_rate=0.0, slippage_rate=0.0)
    w.buy("SOL", price=100.0, usd_amount=100.0)
    tr = w.sell("SOL", price=110.0, fraction=1.0)
    assert tr is not None
    assert tr["pnl"] > 0
    assert math.isclose(w.cash, 110.0, rel_tol=1e-6)
    assert w.get("SOL")["qty"] == 0.0


def test_sell_dust_guard_sells_remainder():
    w = PaperWallet(starting_cash=100.0, fee_rate=0.0, slippage_rate=0.0)
    w.buy("SOL", price=100.0, usd_amount=100.0)
    # selling 99.9% leaves $0.10 of value (< $0.50) -> dust guard sells all
    tr = w.sell("SOL", price=100.0, fraction=0.999)
    assert tr is not None
    assert w.get("SOL")["qty"] == 0.0


def test_sell_rejects_when_no_holding():
    w = PaperWallet(starting_cash=100.0)
    assert w.sell("SOL", price=100.0, fraction=1.0) is None


def test_equity_and_invested_pct():
    w = PaperWallet(starting_cash=100.0, fee_rate=0.0, slippage_rate=0.0)
    w.buy("SOL", price=100.0, usd_amount=50.0)
    eq = w.equity({"SOL": 100.0})
    assert math.isclose(eq, 100.0, rel_tol=1e-6)
    assert math.isclose(w.invested_pct({"SOL": 100.0}), 50.0, rel_tol=1e-6)


def test_unrealized_is_net_of_exit_costs():
    w = PaperWallet(starting_cash=100.0, fee_rate=0.001, slippage_rate=0.0008)
    w.buy("SOL", price=100.0, usd_amount=100.0)
    u = w.unrealized("SOL", 100.0)
    # flat price but exit costs -> slightly negative unrealized
    assert u["usd"] < 0


def test_snapshot_shape():
    w = PaperWallet(starting_cash=100.0)
    w.buy("SOL", price=100.0, usd_amount=50.0)
    snap = w.snapshot({"SOL": 100.0})
    for k in ("cash", "equity", "total_return_pct", "fees_paid",
              "slippage_paid", "positions"):
        assert k in snap
    assert "SOL" in snap["positions"]


def test_roundtrip_persistence():
    w = PaperWallet(starting_cash=100.0)
    w.buy("SOL", price=100.0, usd_amount=50.0)
    d = w.to_dict()
    w2 = PaperWallet()
    w2.from_dict(d)
    assert math.isclose(w2.cash, w.cash, rel_tol=1e-9)
    assert math.isclose(w2.get("SOL")["qty"], w.get("SOL")["qty"], rel_tol=1e-9)
    assert w2.trade_seq == w.trade_seq


def test_reset_clears_state():
    w = PaperWallet(starting_cash=100.0)
    w.buy("SOL", price=100.0, usd_amount=50.0)
    w.reset(200.0)
    assert w.cash == 200.0
    assert w.holdings == {}
    assert w.trade_seq == 0
