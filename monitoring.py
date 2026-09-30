"""Monitoring, alerting and log rotation for the dip-bot.

Three pieces, all dependency-light and safe to import in paper mode:

* ``build_health(bot)``  — a JSON-serialisable liveness/health snapshot used by
  the ``/healthz`` endpoint and by the watchdog.
* ``AlertManager``       — posts alerts to a webhook (``ALERT_WEBHOOK_URL``),
  rate-limited per alert key so a flapping condition can't spam you.
* ``Watchdog``           — a background thread that watches for crash, halt,
  repeated RPC failure and stuck positions, and fires alerts.

Plus ``rotate_log_if_needed`` for size-based log rotation (no external deps).

Nothing here ever reads or logs the private key.
"""

from __future__ import annotations

import json
import os
import threading
import time

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

# ---- tunables (env-overridable) ----
STUCK_POSITION_MIN = float(os.environ.get("STUCK_POSITION_MIN", "240"))
ALERT_COOLDOWN_SEC = float(os.environ.get("ALERT_COOLDOWN_SEC", "900"))
WATCHDOG_INTERVAL_SEC = float(os.environ.get("WATCHDOG_INTERVAL_SEC", "30"))
LOG_MAX_BYTES = int(os.environ.get("LOG_MAX_BYTES", str(5 * 1024 * 1024)))
LOG_BACKUPS = int(os.environ.get("LOG_BACKUPS", "5"))


# --------------------------------------------------------------------------
# log rotation
# --------------------------------------------------------------------------
def rotate_log_if_needed(path: str, max_bytes: int = LOG_MAX_BYTES,
                         backups: int = LOG_BACKUPS) -> bool:
    """Rotate ``path`` -> ``path.1`` .. ``path.N`` when it exceeds max_bytes.

    Returns True if a rotation happened. Never raises.
    """
    try:
        if not os.path.exists(path) or os.path.getsize(path) < max_bytes:
            return False
        for i in range(backups - 1, 0, -1):
            src, dst = f"{path}.{i}", f"{path}.{i + 1}"
            if os.path.exists(src):
                os.replace(src, dst)
        os.replace(path, f"{path}.1")
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# alerting
# --------------------------------------------------------------------------
class AlertManager:
    """Rate-limited webhook alerter. No-op (but still logs) when unconfigured."""

    def __init__(self, webhook_url: str | None = None, cooldown: float = ALERT_COOLDOWN_SEC,
                 log_fn=None):
        self.webhook_url = (webhook_url if webhook_url is not None
                            else os.environ.get("ALERT_WEBHOOK_URL", "")).strip()
        self.cooldown = cooldown
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self._log = log_fn or (lambda *a, **k: None)
        self.sent: list[dict] = []

    def _should_send(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            last = self._last.get(key, 0.0)
            if now - last < self.cooldown:
                return False
            self._last[key] = now
            return True

    def alert(self, key: str, message: str, level: str = "warning") -> bool:
        """Raise an alert unless it is inside its cooldown window.

        Returns True when the alert was *raised* (passed the cooldown and was
        recorded/logged), independent of whether a webhook is configured or the
        webhook POST succeeded. Webhook delivery failures are logged separately.
        """
        if not self._should_send(key):
            return False
        rec = {"ts": time.time(), "key": key, "level": level, "message": message}
        self.sent.append(rec)
        self.sent = self.sent[-100:]
        self._log(f"ALERT [{level}] {message}", "error" if level == "critical" else "warn")
        if not self.webhook_url:
            return True
        payload = {"text": f"[dipbot/{level}] {message}",
                   "content": f"[dipbot/{level}] {message}",
                   "key": key, "level": level}
        try:
            if requests is not None:
                requests.post(self.webhook_url, json=payload, timeout=8)
            else:  # pragma: no cover - fallback when requests is absent
                import urllib.request
                req = urllib.request.Request(
                    self.webhook_url, data=json.dumps(payload).encode(),
                    headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=8)
            return True
        except Exception as e:
            self._log(f"alert webhook failed: {e}", "warn")
            return False


# --------------------------------------------------------------------------
# health snapshot
# --------------------------------------------------------------------------
def _loop_alive() -> bool:
    return any(t.name == "dipbot-loop" and t.is_alive()
               for t in threading.enumerate())


def build_health(bot, kill_switch_path: str = "") -> dict:
    """Build a JSON-serialisable health snapshot. Never raises."""
    now = time.time()
    out: dict = {"ok": True, "ts": now, "checks": {}}
    try:
        interval = float(bot.cfg.get("tick_interval_sec", 5) or 5)
        last_tick = float(getattr(bot, "last_tick_ts", 0) or 0)
        tick_age = (now - last_tick) if last_tick else None
        alive = _loop_alive()
        # A fresh tick is the primary liveness signal: if the loop thread died,
        # last_tick_ts stops advancing and tick_age grows. A tick older than 6
        # intervals (min 60s) means the loop is stuck/dead.
        stale_after = max(60.0, interval * 6)
        loop_ok = tick_age is None or tick_age <= stale_after

        positions = {}
        try:
            for a in bot.assets:
                h = bot.wallet.get(a)
                if h.get("qty", 0) > 0:
                    positions[a] = {"qty": round(h["qty"], 6),
                                    "avg_entry": round(h.get("avg_entry", 0), 10)}
        except Exception:
            pass

        live: dict = {}
        try:
            live = bot.live.status() if getattr(bot, "live", None) else {"available": False}
        except Exception:
            live = {"available": False}

        ks_active = bool(kill_switch_path and os.path.exists(kill_switch_path))

        out["checks"] = {
            "loop_alive": alive,
            "loop_ok": loop_ok,
            "last_tick_age_sec": round(tick_age, 1) if tick_age is not None else None,
            "tick_interval_sec": interval,
            "running": bool(getattr(bot, "running", False)),
            "halted": bool(getattr(bot, "halted", False)),
            "halt_reason": getattr(bot, "halt_reason", ""),
            "feed_live": bool(getattr(bot.feed, "live", False)),
            "price_source": getattr(bot.feed, "source", ""),
            "feed_errors": dict(getattr(bot.feed, "errors", {}) or {}),
            "open_positions": positions,
            "open_position_count": len(positions),
            "live_available": bool(live.get("available")),
            "live_enabled": bool(live.get("enabled")),
            "live_armed": bool(live.get("armed")),
            "live_dryrun": bool(live.get("dryrun", True)),
            "live_halted": bool(live.get("halted")),
            "live_rpc_fails": int(live.get("rpc_fails", 0) or 0),
            "live_queue_depth": int(live.get("queue_depth", 0) or 0),
            "live_last_error": live.get("last_error", ""),
            "kill_switch_active": ks_active,
            "kill_switch_path": kill_switch_path,
        }
        # overall ok: loop healthy, not halted, kill switch not tripped
        out["ok"] = bool(loop_ok and not out["checks"]["halted"] and not ks_active)
    except Exception as e:  # never let health checking crash the caller
        out["ok"] = False
        out["error"] = f"{type(e).__name__}: {e}"
    return out


# --------------------------------------------------------------------------
# watchdog
# --------------------------------------------------------------------------
class Watchdog:
    """Background thread that alerts on crash / halt / RPC failure / stuck position."""

    def __init__(self, bot, alerter: AlertManager, kill_switch_path: str = "",
                 interval: float = WATCHDOG_INTERVAL_SEC):
        self.bot = bot
        self.alerter = alerter
        self.kill_switch_path = kill_switch_path
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pos_since: dict[str, float] = {}

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="dipbot-watchdog")
        self._thread.start()

    def stop(self):
        self._stop.set()

    def check_once(self) -> list[str]:
        """Run one pass; return the list of alert keys fired (for tests)."""
        fired: list[str] = []
        h = build_health(self.bot, self.kill_switch_path)
        c = h.get("checks", {})

        if not c.get("loop_ok", True):
            age = c.get("last_tick_age_sec")
            if self.alerter.alert("loop_stuck",
                                  f"bot loop stalled — last tick {age}s ago", "critical"):
                fired.append("loop_stuck")

        if c.get("halted"):
            if self.alerter.alert("bot_halted",
                                  f"bot halted: {c.get('halt_reason', '')}", "warning"):
                fired.append("bot_halted")

        if c.get("live_halted"):
            if self.alerter.alert("live_halted",
                                  f"live trading halted: {c.get('live_last_error', '')}",
                                  "critical"):
                fired.append("live_halted")

        if int(c.get("live_rpc_fails", 0)) >= 3:
            if self.alerter.alert("rpc_failing",
                                  f"RPC failing ({c.get('live_rpc_fails')} consecutive)",
                                  "warning"):
                fired.append("rpc_failing")

        if c.get("kill_switch_active"):
            if self.alerter.alert("kill_switch",
                                  "kill switch file present — trading halted", "critical"):
                fired.append("kill_switch")

        # stuck position: open longer than STUCK_POSITION_MIN with no exit
        now = time.time()
        open_assets = set(c.get("open_positions", {}) or {})
        for a in open_assets:
            self._pos_since.setdefault(a, now)
        for a in list(self._pos_since):
            if a not in open_assets:
                self._pos_since.pop(a, None)
        for a, since in self._pos_since.items():
            if (now - since) / 60.0 >= STUCK_POSITION_MIN:
                if self.alerter.alert(f"stuck_position:{a}",
                                      f"position {a} open > {STUCK_POSITION_MIN:.0f} min "
                                      f"without exit", "warning"):
                    fired.append(f"stuck_position:{a}")
        return fired

    def _run(self):
        while not self._stop.wait(self.interval):
            try:
                self.check_once()
            except Exception:
                pass
