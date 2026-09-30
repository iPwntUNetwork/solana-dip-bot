"""Unit tests for the live engine: position sizing + idempotent order handling.

No network, no real funds. The Jupiter client and the Solana RPC helpers are
stubbed so we can assert exactly what the engine would do.
"""

from __future__ import annotations

import types

import pytest

import live_solana as ls
import solana_wallet as sw


class _FakeFeed:
    live = True


class _FakeWallet:
    def __init__(self):
        self.holdings = {}

    def get(self, asset):
        return self.holdings.get(asset, {"qty": 0.0})


class _FakeBot:
    def __init__(self, prices, assets=("SOL", "WIF")):
        self.cfg = {"live": {"enabled": True, "dryrun": True,
                             "max_trade_usd": 2.0, "min_trade_usd": 1.0,
                             "gas_reserve_sol": 0.02, "slippage_bps": 100,
                             "price_guard_pct": 2.0, "max_impact_pct": 1.0,
                             "rpc_url": "http://rpc"}}
        self.assets = list(assets)
        self.prices = dict(prices)
        self.feed = _FakeFeed()
        self.wallet = _FakeWallet()
        self.logs = []

    def log(self, msg, level="info"):
        self.logs.append((level, msg))

    def _save_cfg(self):
        pass


@pytest.fixture()
def trader(monkeypatch, tmp_path):
    monkeypatch.setattr(ls, "DATA", str(tmp_path))
    monkeypatch.setattr(ls, "STATE_PATH", str(tmp_path / "live_state.json"))
    bot = _FakeBot({"SOL": 100.0, "WIF": 1.0})
    t = ls.LiveTrader(bot)
    # neutralise the network-facing gates
    monkeypatch.setattr(t, "deps_ok", lambda: True)
    monkeypatch.setattr(t, "_rpc_healthy", lambda: True)
    monkeypatch.setattr(t, "_refresh_balances", lambda force=False: True)
    t.armed = True
    t.key_address = "FakeAddr111111111111111111111111111111111111"
    t.balances = {"SOL": 1.0, "WIF": 0.0}
    return t


def _quote(in_amount, out_amount, impact="0.1"):
    return {"inAmount": str(in_amount), "outAmount": str(out_amount),
            "priceImpactPct": impact}


def test_can_trade_requires_enabled_armed_not_halted(trader):
    assert trader.can_trade() is True
    trader.armed = False
    assert trader.can_trade() is False
    trader.armed = True
    trader.st["halted"] = True
    assert trader.can_trade() is False


def test_is_live_money_false_in_dryrun(trader):
    assert trader.is_live_money() is False
    trader.cfg["dryrun"] = False
    assert trader.is_live_money() is True


def test_buy_sizing_capped_by_max_trade_usd(trader, monkeypatch):
    captured = {}
    monkeypatch.setattr(trader, "_swap",
                        lambda *a, **kw: captured.update(kw) or captured.update({"args": a}))
    # live equity = 1 SOL * $100 = $100; frac 0.5 -> $50, capped to $2
    trader._execute({"asset": "WIF", "side": "buy", "frac": 0.5,
                     "paper_usd": 50.0, "paper_px": 1.0})
    assert captured["args"][2] == 2.0  # usd passed to _swap


def test_buy_sizing_respects_gas_reserve(trader, monkeypatch):
    captured = {}
    monkeypatch.setattr(trader, "_swap",
                        lambda *a, **kw: captured.update({"args": a}))
    trader.balances = {"SOL": 0.031, "WIF": 0.0}  # 0.011 SOL free = $1.10
    trader._execute({"asset": "WIF", "side": "buy", "frac": 1.0,
                     "paper_usd": 100.0, "paper_px": 1.0})
    assert captured["args"][2] == pytest.approx(1.1, abs=1e-6)


def test_buy_skipped_below_minimum(trader, monkeypatch):
    called = {"n": 0}
    monkeypatch.setattr(trader, "_swap", lambda *a, **kw: called.update(n=called["n"] + 1))
    trader.balances = {"SOL": 0.0205, "WIF": 0.0}  # ~$0.05 free -> under $1 min
    trader._execute({"asset": "WIF", "side": "buy", "frac": 1.0,
                     "paper_usd": 100.0, "paper_px": 1.0})
    assert called["n"] == 0


def test_sell_skipped_when_no_live_position(trader, monkeypatch):
    called = {"n": 0}
    monkeypatch.setattr(trader, "_swap", lambda *a, **kw: called.update(n=called["n"] + 1))
    trader.balances = {"SOL": 1.0, "WIF": 0.0}
    trader._execute({"asset": "WIF", "side": "sell", "frac": 1.0,
                     "paper_usd": 1.0, "paper_px": 1.0})
    assert called["n"] == 0


def test_sell_full_exit_allowed_below_minimum(trader, monkeypatch):
    """A stop-loss full exit must not be blocked by the dust minimum."""
    captured = {}
    monkeypatch.setattr(trader, "_swap",
                        lambda *a, **kw: captured.update({"args": a, "kw": kw}))
    trader.balances = {"SOL": 1.0, "WIF": 0.5}  # $0.50 position, under $1 min
    trader._execute({"asset": "WIF", "side": "sell", "frac": 1.0,
                     "paper_usd": 0.5, "paper_px": 1.0})
    assert "args" in captured  # full exit still went through


def test_dryrun_swap_does_not_broadcast(trader, monkeypatch):
    trader.cfg["dryrun"] = True
    trader.jup = types.SimpleNamespace(
        quote=lambda *a, **kw: _quote(20_000_000, 2_000_000))
    broadcast_calls = {"n": 0}
    monkeypatch.setattr(sw, "broadcast",
                        lambda *a, **kw: broadcast_calls.update(n=broadcast_calls["n"] + 1))
    trader._swap("SOL", "WIF", 2.0, 1.0,
                 {"side": "buy", "asset": "WIF", "frac": 0.5, "paper_px": 1.0}, 100.0)
    assert broadcast_calls["n"] == 0


def test_unconfirmed_tx_is_never_re_sent(trader, monkeypatch):
    """If confirmation times out and the chain can't verify, do NOT re-broadcast."""
    trader.cfg["dryrun"] = False
    trader.jup = types.SimpleNamespace(
        quote=lambda *a, **kw: _quote(20_000_000, 2_000_000),
        build_swap=lambda *a, **kw: b"unsigned")
    monkeypatch.setattr(ls, "load_keypair", lambda: types.SimpleNamespace(
        pubkey=lambda: "FakeAddr111111111111111111111111111111111111"))
    monkeypatch.setattr(ls.JupiterExec, "sign_versioned",
                        staticmethod(lambda raw, kp: b"signed"))
    monkeypatch.setattr(sw, "get_latest_blockhash", lambda rpc: ("hash", 100))
    broadcast_calls = {"n": 0}

    def _broadcast(rpc, signed, timeout=20):
        broadcast_calls["n"] += 1
        return "SIGabc"

    monkeypatch.setattr(sw, "broadcast", _broadcast)
    monkeypatch.setattr(sw, "wait_confirmed", lambda *a, **kw: False)
    monkeypatch.setattr(trader, "_verify_landed", lambda rpc, sig: None)
    trader._swap("SOL", "WIF", 2.0, 1.0,
                 {"side": "buy", "asset": "WIF", "frac": 0.5, "paper_px": 1.0}, 100.0)
    assert broadcast_calls["n"] == 1  # exactly one send, never re-sent


def test_price_guard_rejects_divergent_quote(trader, monkeypatch):
    trader.cfg["dryrun"] = True
    # implied out price wildly off the feed -> guard must reject
    trader.jup = types.SimpleNamespace(
        quote=lambda *a, **kw: _quote(20_000_000, 200_000))  # 10x off
    booked = {"n": 0}
    monkeypatch.setattr(trader, "_book_fill", lambda *a, **kw: booked.update(n=booked["n"] + 1))
    trader._swap("SOL", "WIF", 2.0, 1.0,
                 {"side": "buy", "asset": "WIF", "frac": 0.5, "paper_px": 1.0}, 100.0)
    assert booked["n"] == 0


def test_impact_guard_rejects_high_impact(trader, monkeypatch):
    trader.cfg["dryrun"] = True
    trader.jup = types.SimpleNamespace(
        quote=lambda *a, **kw: _quote(20_000_000, 2_000_000, impact="5.0"))
    booked = {"n": 0}
    monkeypatch.setattr(trader, "_book_fill", lambda *a, **kw: booked.update(n=booked["n"] + 1))
    trader._swap("SOL", "WIF", 2.0, 1.0,
                 {"side": "buy", "asset": "WIF", "frac": 0.5, "paper_px": 1.0}, 100.0)
    assert booked["n"] == 0


def test_daily_loss_halt_triggers(trader):
    trader.cfg["max_daily_loss_usd"] = 5.0
    trader.st["realized_today_usd"] = -6.0
    trader._book_fill({"side": "sell", "asset": "WIF", "frac": 1.0, "paper_px": 1.0},
                      "WIF", "SOL", 1.0, 1.0, None)
    assert trader.st["halted"] is True
    assert "daily-loss" in trader.st["halt_reason"]


def test_rpc_failures_halt_after_threshold(trader, monkeypatch):
    # live_solana imported the symbol directly, so patch it there
    monkeypatch.setattr(ls, "get_latest_blockhash",
                        lambda rpc: (_ for _ in ()).throw(RuntimeError("down")))
    for _ in range(3):
        ls.LiveTrader._rpc_healthy(trader)  # call the real impl (fixture stubs it)
    assert trader.st["halted"] is True
    assert "RPC unreachable" in trader.st["halt_reason"]
