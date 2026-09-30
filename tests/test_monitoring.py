"""Unit tests for monitoring: health snapshot, alerting, watchdog, log rotation."""

from __future__ import annotations

import os
import time

from monitoring import AlertManager, Watchdog, build_health, rotate_log_if_needed


class _Feed:
    live = True
    source = "binance-spot-live"
    errors: dict = {}


class _Wallet:
    def __init__(self, holdings=None):
        self.holdings = holdings or {}

    def get(self, a):
        return self.holdings.get(a, {"qty": 0.0, "avg_entry": 0.0})


class _Live:
    def __init__(self, **kw):
        self._d = {"available": True, "enabled": True, "armed": True,
                   "dryrun": True, "halted": False, "rpc_fails": 0,
                   "queue_depth": 0, "last_error": ""}
        self._d.update(kw)

    def status(self):
        return dict(self._d)


class _Bot:
    def __init__(self, **kw):
        self.cfg = {"tick_interval_sec": 5}
        self.assets = ["SOL", "WIF"]
        self.feed = _Feed()
        self.wallet = _Wallet(kw.pop("holdings", None))
        self.live = kw.pop("live", _Live())
        self.running = kw.pop("running", True)
        self.halted = kw.pop("halted", False)
        self.halt_reason = kw.pop("halt_reason", "")
        self.last_tick_ts = kw.pop("last_tick_ts", time.time())
        self.logs = []

    def log(self, m, lvl="info"):
        self.logs.append((lvl, m))


def test_build_health_ok_shape():
    h = build_health(_Bot())
    assert h["ok"] is True
    c = h["checks"]
    for k in ("loop_alive", "loop_ok", "halted", "feed_live", "open_positions",
              "live_armed", "live_dryrun", "kill_switch_active"):
        assert k in c


def test_build_health_flags_halt():
    h = build_health(_Bot(halted=True, halt_reason="daily-loss"))
    assert h["ok"] is False
    assert h["checks"]["halted"] is True


def test_build_health_flags_stale_tick():
    h = build_health(_Bot(last_tick_ts=time.time() - 9999))
    assert h["checks"]["loop_ok"] is False
    assert h["ok"] is False


def test_build_health_reports_open_positions():
    h = build_health(_Bot(holdings={"SOL": {"qty": 1.5, "avg_entry": 100.0}}))
    assert h["checks"]["open_position_count"] == 1
    assert "SOL" in h["checks"]["open_positions"]


def test_build_health_kill_switch(tmp_path):
    ks = tmp_path / "KILL"
    ks.write_text("stop")
    h = build_health(_Bot(), kill_switch_path=str(ks))
    assert h["checks"]["kill_switch_active"] is True
    assert h["ok"] is False


def test_alert_manager_rate_limits():
    a = AlertManager(webhook_url="", cooldown=999)
    assert a.alert("k", "first") is True    # raised (no webhook needed)
    assert a.alert("k", "second") is False  # inside cooldown -> suppressed
    assert len(a.sent) == 1                 # only the first was recorded


def test_alert_manager_records_and_logs():
    logged = []
    a = AlertManager(webhook_url="", cooldown=0, log_fn=lambda m, lvl="warn": logged.append(m))
    a.alert("k", "boom", "critical")
    assert any("boom" in m for m in logged)


def test_watchdog_fires_on_halt():
    a = AlertManager(webhook_url="", cooldown=0)
    w = Watchdog(_Bot(halted=True, halt_reason="x"), a)
    fired = w.check_once()
    assert "bot_halted" in fired


def test_watchdog_fires_on_rpc_failures():
    a = AlertManager(webhook_url="", cooldown=0)
    w = Watchdog(_Bot(live=_Live(rpc_fails=5)), a)
    assert "rpc_failing" in w.check_once()


def test_watchdog_fires_on_kill_switch(tmp_path):
    ks = tmp_path / "KILL"
    ks.write_text("x")
    a = AlertManager(webhook_url="", cooldown=0)
    w = Watchdog(_Bot(), a, kill_switch_path=str(ks))
    assert "kill_switch" in w.check_once()


def test_watchdog_stuck_position(monkeypatch):
    a = AlertManager(webhook_url="", cooldown=0)
    bot = _Bot(holdings={"SOL": {"qty": 1.0, "avg_entry": 1.0}})
    w = Watchdog(bot, a)
    w.check_once()  # registers the position
    # pretend it has been open a long time
    w._pos_since["SOL"] = time.time() - 99999
    assert "stuck_position:SOL" in w.check_once()


def test_rotate_log_if_needed(tmp_path):
    p = tmp_path / "bot.log"
    p.write_text("x" * 100)
    assert rotate_log_if_needed(str(p), max_bytes=10, backups=3) is True
    assert os.path.exists(str(p) + ".1")
    assert not p.exists()


def test_rotate_log_noop_when_small(tmp_path):
    p = tmp_path / "bot.log"
    p.write_text("small")
    assert rotate_log_if_needed(str(p), max_bytes=10_000) is False
    assert p.exists()
