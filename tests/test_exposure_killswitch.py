"""Unit tests for the live total-exposure cap and the filesystem kill switch."""

from __future__ import annotations

import os

import pytest

import live_solana as ls


class _Feed:
    live = True


class _Wallet:
    def get(self, a):
        return {"qty": 0.0}


class _Bot:
    def __init__(self, prices):
        self.cfg = {"live": {"enabled": True, "dryrun": True,
                             "max_trade_usd": 100.0, "min_trade_usd": 1.0,
                             "gas_reserve_sol": 0.0, "slippage_bps": 100,
                             "price_guard_pct": 2.0, "max_impact_pct": 1.0,
                             "rpc_url": "http://rpc"}}
        self.assets = ["SOL", "WIF"]
        self.prices = dict(prices)
        self.feed = _Feed()
        self.wallet = _Wallet()
        self.logs = []

    def log(self, m, lvl="info"):
        self.logs.append((lvl, m))

    def _save_cfg(self):
        pass


@pytest.fixture()
def trader(monkeypatch, tmp_path):
    monkeypatch.setattr(ls, "DATA", str(tmp_path))
    monkeypatch.setattr(ls, "STATE_PATH", str(tmp_path / "live_state.json"))
    monkeypatch.delenv("KILL_SWITCH_PATH", raising=False)
    monkeypatch.delenv("KILL_SWITCH_FLATTEN", raising=False)
    bot = _Bot({"SOL": 100.0, "WIF": 1.0})
    t = ls.LiveTrader(bot)
    monkeypatch.setattr(t, "deps_ok", lambda: True)
    monkeypatch.setattr(t, "_rpc_healthy", lambda: True)
    monkeypatch.setattr(t, "_refresh_balances", lambda force=False: True)
    t.armed = True
    t.key_address = "FakeAddr111111111111111111111111111111111111"
    t.balances = {"SOL": 10.0, "WIF": 0.0}
    return t


# ---------------- exposure cap ----------------
def test_exposure_cap_blocks_buy_when_at_cap(trader, monkeypatch):
    trader.cfg["max_total_exposure_usd"] = 5.0
    trader.st["positions"] = {"WIF": {"qty": 5.0, "cost_usd": 5.0}}  # $5 at $1
    called = {"n": 0}
    monkeypatch.setattr(trader, "_swap", lambda *a, **k: called.update(n=called["n"] + 1))
    trader._execute({"asset": "WIF", "side": "buy", "frac": 1.0,
                     "paper_usd": 10.0, "paper_px": 1.0})
    assert called["n"] == 0


def test_exposure_cap_limits_buy_to_remaining_room(trader, monkeypatch):
    trader.cfg["max_total_exposure_usd"] = 5.0
    trader.st["positions"] = {"WIF": {"qty": 3.0, "cost_usd": 3.0}}  # $3 -> $2 room
    captured = {}
    monkeypatch.setattr(trader, "_swap", lambda *a, **k: captured.update({"args": a}))
    trader._execute({"asset": "WIF", "side": "buy", "frac": 1.0,
                     "paper_usd": 100.0, "paper_px": 1.0})
    assert captured["args"][2] == pytest.approx(2.0, abs=1e-6)


def test_exposure_cap_zero_means_unset(trader, monkeypatch):
    trader.cfg["max_total_exposure_usd"] = 0.0
    captured = {}
    monkeypatch.setattr(trader, "_swap", lambda *a, **k: captured.update({"args": a}))
    trader._execute({"asset": "WIF", "side": "buy", "frac": 0.5,
                     "paper_usd": 50.0, "paper_px": 1.0})
    assert "args" in captured  # not blocked


def test_current_exposure_marks_to_market(trader):
    trader.st["positions"] = {"WIF": {"qty": 2.0, "cost_usd": 1.0}}
    assert trader._current_exposure_usd({"WIF": 3.0}) == pytest.approx(6.0)


def test_arm_rejects_real_money_without_exposure_cap(trader, monkeypatch):
    trader.cfg["dryrun"] = False
    trader.cfg["vault_address"] = "VaultAddr1111111111111111111111111111111111"
    trader.cfg["max_total_exposure_usd"] = 0.0
    monkeypatch.setattr(ls, "load_keypair", lambda: type("K", (), {"pubkey": lambda s: "A"})())
    monkeypatch.setattr(ls, "get_latest_blockhash", lambda rpc: ("h", 1))
    monkeypatch.setattr(ls, "get_balances", lambda *a, **k: {"SOL": 1.0})
    res = trader.arm()
    assert res["ok"] is False
    assert "max_total_exposure_usd" in res["error"]


# ---------------- kill switch ----------------
def test_kill_switch_inactive_by_default(trader):
    assert trader.kill_switch_active() is False
    assert trader.can_trade() is True


def test_kill_switch_blocks_trading(trader, tmp_path):
    ks = tmp_path / "KILL"
    ks.write_text("stop")
    trader.cfg["_ks"] = str(ks)
    os.environ["KILL_SWITCH_PATH"] = str(ks)
    try:
        assert trader.kill_switch_active() is True
        assert trader.can_trade() is False
    finally:
        os.environ.pop("KILL_SWITCH_PATH", None)


def test_tick_halts_on_kill_switch(trader, tmp_path):
    ks = tmp_path / "KILL"
    ks.write_text("stop")
    os.environ["KILL_SWITCH_PATH"] = str(ks)
    try:
        trader.tick({"SOL": 100.0, "WIF": 1.0})
        assert trader.st["halted"] is True
        assert "kill switch" in trader.st["halt_reason"]
    finally:
        os.environ.pop("KILL_SWITCH_PATH", None)


def test_kill_switch_flatten_enqueues_sells(trader, tmp_path):
    ks = tmp_path / "KILL"
    ks.write_text("stop")
    os.environ["KILL_SWITCH_PATH"] = str(ks)
    os.environ["KILL_SWITCH_FLATTEN"] = "true"
    trader.st["positions"] = {"WIF": {"qty": 2.0, "cost_usd": 2.0}}
    try:
        trader.tick({"SOL": 100.0, "WIF": 1.0})
        job = trader.queue.get_nowait()
        assert job["side"] == "sell" and job["force"] is True and job["asset"] == "WIF"
    finally:
        os.environ.pop("KILL_SWITCH_PATH", None)
        os.environ.pop("KILL_SWITCH_FLATTEN", None)


def test_forced_sell_allowed_while_halted(trader, monkeypatch):
    """A kill-switch flatten must be able to exit even when halted."""
    trader.st["halted"] = True
    captured = {}
    monkeypatch.setattr(trader, "_swap", lambda *a, **k: captured.update({"args": a}))
    trader.balances = {"SOL": 1.0, "WIF": 2.0}
    trader._execute({"asset": "WIF", "side": "sell", "frac": 1.0,
                     "paper_usd": 2.0, "paper_px": 1.0, "force": True})
    assert "args" in captured


def test_forced_buy_is_ignored(trader, monkeypatch):
    called = {"n": 0}
    monkeypatch.setattr(trader, "_swap", lambda *a, **k: called.update(n=called["n"] + 1))
    trader._execute({"asset": "WIF", "side": "buy", "frac": 1.0,
                     "paper_usd": 2.0, "paper_px": 1.0, "force": True})
    assert called["n"] == 0


def test_status_reports_exposure_and_kill_switch(trader):
    trader.cfg["max_total_exposure_usd"] = 5.0
    trader.st["positions"] = {"WIF": {"qty": 2.0, "cost_usd": 2.0}}
    s = trader.status()
    assert s["max_total_exposure_usd"] == 5.0
    assert s["current_exposure_usd"] == pytest.approx(2.0)
    assert s["kill_switch_active"] is False
