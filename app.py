"""Flask server: dip-bot paper loop, dashboard API. Protected by login + UA gate.

Auth model (defense in depth):
  1. UA gate: requests without the exact required User-Agent get a bare 404,
     as if nothing runs here. (Obscurity layer — slows scanners, not real security.)
  2. Login: username + password from .env (or auto-generated on first boot),
     session cookie, brute-force lockout. THIS is the real security.
Transport (HTTPS/Tailscale) is still on you — see README security section.
"""

from __future__ import annotations

import hmac
import os
import secrets
import signal
import threading
import time
from datetime import timedelta
from functools import wraps

from flask import Flask, jsonify, redirect, request, send_from_directory, session

from bot import Bot
from monitoring import AlertManager, Watchdog, build_health
from price_feed import PriceFeed

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
os.makedirs(DATA, exist_ok=True)


# ---------------- .env ----------------
def _load_env(path: str):
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip("'").strip('"')
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


_load_env(os.path.join(BASE, ".env"))

ADMIN_USER = os.environ.get("ADMIN_USER", "")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "")
ADMIN_PASS_HASH = os.environ.get("ADMIN_PASS_HASH", "")
REQUIRE_UA = os.environ.get("REQUIRE_USER_AGENT", "Mozilla/5.0 PradaGangMafia")
ENFORCE_UA = os.environ.get("ENFORCE_USER_AGENT", "true").lower() in ("1", "true", "yes", "on")
UA_MODE = os.environ.get("UA_MODE", "exact").lower()  # exact | contains
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "false").lower() in ("1", "true", "yes", "on")
REMEMBER_DAYS = int(os.environ.get("REMEMBER_DAYS", "30") or 30)
# Independent filesystem kill switch: if this file exists, trading halts.
KILL_SWITCH_PATH = os.environ.get("KILL_SWITCH_PATH", os.path.join(DATA, "KILL"))


def _get_secret() -> str:
    env = os.environ.get("SECRET_KEY", "")
    if env:
        return env
    p = os.path.join(DATA, ".secret_key")
    try:
        with open(p) as f:
            s = f.read().strip()
            if s:
                return s
    except OSError:
        pass
    s = secrets.token_hex(32)
    try:
        with open(p, "w") as f:
            f.write(s)
        os.chmod(p, 0o600)
    except OSError:
        pass
    return s


_GENERATED_CREDS = None
_CREDS_SRC = ".env"
if not ADMIN_USER or (not ADMIN_PASS and not ADMIN_PASS_HASH):
    # Fail safe, never lock out: reuse saved creds if present, else generate
    # random ones, print once + save to disk.
    _creds_file = os.path.join(DATA, ".admin_pass")
    _saved = ""
    try:
        with open(_creds_file) as f:
            _saved = f.read().strip()
    except OSError:
        pass
    if _saved and ":" in _saved:
        ADMIN_USER, ADMIN_PASS = _saved.split(":", 1)
        _CREDS_SRC = "data/.admin_pass (SET YOUR OWN in .env!)"
    else:
        ADMIN_USER = "admin"
        ADMIN_PASS = secrets.token_urlsafe(16)
        _GENERATED_CREDS = (ADMIN_USER, ADMIN_PASS)
        _CREDS_SRC = "first-boot generated (SET YOUR OWN in .env!)"
        try:
            with open(_creds_file, "w") as f:
                f.write(f"{ADMIN_USER}:{ADMIN_PASS}\n")
            os.chmod(_creds_file, 0o600)
        except OSError:
            pass


app = Flask(__name__)
app.secret_key = _get_secret()
app.permanent_session_lifetime = timedelta(days=max(1, REMEMBER_DAYS))
app.config.update(SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=COOKIE_SECURE)

bot = Bot()


# ---------------- auth helpers ----------------
_login_fails = {}  # ip -> [count, window_start_ts]

_sessions = set()  # valid server-side session ids — logout must truly kill
_SESSIONS_FILE = os.path.join(DATA, ".sessions")


def _load_sessions():
    try:
        with open(_SESSIONS_FILE) as f:
            for line in f:
                line = line.strip()
                if line:
                    _sessions.add(line)
    except OSError:
        pass


def _save_sessions():
    try:
        with open(_SESSIONS_FILE, "w") as f:
            for sid in sorted(_sessions):
                f.write(sid + "\n")
        os.chmod(_SESSIONS_FILE, 0o600)
    except OSError:
        pass


_load_sessions()


def _authed() -> bool:
    return session.get("auth") == "ok" and session.get("sid") in _sessions


def _rate_ok(ip: str) -> bool:
    now = time.time()
    ent = _login_fails.get(ip)
    if not ent:
        return True
    count, first = ent
    if now - first > 300:
        _login_fails.pop(ip, None)
        return True
    return count < 5


def _rate_hit(ip: str):
    now = time.time()
    ent = _login_fails.get(ip)
    if not ent or now - ent[1] > 300:
        _login_fails[ip] = [1, now]
    else:
        ent[0] += 1


def _check_creds(user: str, pw: str) -> bool:
    try:
        if not user or not pw:
            return False
        if not hmac.compare_digest(user, ADMIN_USER):
            return False
        if ADMIN_PASS_HASH:
            from werkzeug.security import check_password_hash
            return check_password_hash(ADMIN_PASS_HASH, pw)
        return hmac.compare_digest(pw, ADMIN_PASS)
    except Exception:
        return False


def _safe_next(value: str) -> str:
    if value and value.startswith("/") and not value.startswith("//"):
        return value
    return "/"


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not _authed():
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "login required"}), 401
            return redirect("/login?next=" + request.path)
        return fn(*a, **kw)
    return wrapper


LOGIN_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>DipBot Login</title>
<style>
body{background:#0b0e14;color:#e6e9f0;font-family:-apple-system,sans-serif;
display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}
.box{background:#151b26;border:1px solid #232b3a;border-radius:12px;padding:28px;width:320px}
h1{font-size:20px;margin:0 0 4px}.muted{color:#8b93a7;font-size:13px;margin:0 0 16px}
.err{background:#5c1a1a;border:1px solid #ef4444;color:#fca5a5;border-radius:7px;
padding:8px 10px;font-size:13px;margin-bottom:12px}
input{width:100%;box-sizing:border-box;background:#0e131c;color:#e6e9f0;
border:1px solid #2a3448;border-radius:7px;padding:10px;margin-bottom:10px;font-size:14px}
button{width:100%;background:#1d4ed8;color:#fff;border:none;border-radius:7px;
padding:11px;font-size:14px;font-weight:700;cursor:pointer}
</style></head><body><div class="box">
<h1>🤖 DipBot</h1><p class="muted">Private panel — log in to continue</p>
{error}
<form method="post" action="/login">
<input type="hidden" name="next" value="{next}">
<input name="username" placeholder="Username" autocomplete="username" required>
<input name="password" type="password" placeholder="Password" autocomplete="current-password" required>
<button type="submit">Log in</button>
</form></div></body></html>"""


def _login_page(error: str = "", nxt: str = "/", status: int = 200):
    err = f'<div class="err">{error}</div>' if error else ""
    safe = _safe_next(nxt).replace('"', "")
    return LOGIN_HTML.replace("{error}", err).replace("{next}", safe), status


# ---------------- request gates ----------------
@app.before_request
def _ua_gate():
    # /healthz is exempt so external uptime monitors (which cannot set a custom
    # User-Agent) can reach it. It returns only a minimal payload when the
    # caller is not authenticated.
    if request.path == "/healthz":
        return None
    if ENFORCE_UA and REQUIRE_UA:
        ua = request.headers.get("User-Agent", "")
        ok = (REQUIRE_UA in ua) if UA_MODE == "contains" else (ua == REQUIRE_UA)
        if not ok:
            return ("Not found", 404)  # pretend nothing runs here


@app.after_request
def _cors(resp):
    # Same-origin panel: do NOT hand out a wildcard CORS grant. A wildcard
    # Access-Control-Allow-Origin on an authenticated panel lets any site the
    # operator visits read the API. Only echo an allowed origin if configured.
    allowed = os.environ.get("ALLOWED_ORIGIN", "").strip()
    if allowed:
        resp.headers["Access-Control-Allow-Origin"] = allowed
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Methods"] = "GET,POST,OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    # Security headers (P1 hardening). The panel is a self-contained page with
    # inline styles/scripts, so CSP allows 'unsafe-inline' but blocks external
    # script/frame/object injection and clickjacking.
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; "
        "form-action 'self'; object-src 'none'")
    # HSTS only when the panel is actually served over TLS (behind a proxy).
    if COOKIE_SECURE or os.environ.get("ENABLE_HSTS", "").lower() in ("1", "true", "yes", "on"):
        resp.headers.setdefault("Strict-Transport-Security",
                                "max-age=31536000; includeSubDomains")
    return resp


# ---------------- public: login ----------------
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        if _authed():
            return redirect(_safe_next(request.args.get("next", "/")))
        return _login_page(nxt=request.args.get("next", "/"))
    ip = request.remote_addr or "?"
    if not _rate_ok(ip):
        return _login_page("Too many attempts — locked for a few minutes.",
                           request.form.get("next", "/"), 429)
    if _check_creds(request.form.get("username", ""),
                    request.form.get("password", "")):
        _login_fails.pop(ip, None)
        session.permanent = True
        sid = secrets.token_urlsafe(24)
        _sessions.add(sid)
        if len(_sessions) > 200:  # prune oldest, keep the newest 100
            for old in sorted(_sessions)[:len(_sessions) - 100]:
                _sessions.discard(old)
        _save_sessions()
        session["auth"] = "ok"
        session["user"] = ADMIN_USER
        session["sid"] = sid
        return redirect(_safe_next(request.form.get("next", "/")))
    _rate_hit(ip)
    return _login_page("Invalid username or password.",
                       request.form.get("next", "/"), 401)


@app.route("/logout")
def logout():
    sid = session.get("sid")
    if sid in _sessions:
        _sessions.discard(sid)
        _save_sessions()
    session.clear()
    return redirect("/login")


# ---------------- protected: dashboard + API ----------------
@app.route("/")
@login_required
def index():
    return send_from_directory(os.path.join(BASE, "static"), "dashboard.html")


@app.route("/healthz")
def healthz():
    """Liveness/health probe. Minimal when unauthenticated, full when authed."""
    h = build_health(bot, KILL_SWITCH_PATH)
    if not _authed():
        return jsonify({"ok": h.get("ok", False),
                        "status": "ok" if h.get("ok") else "degraded",
                        "ts": h.get("ts")}), (200 if h.get("ok") else 503)
    return jsonify(h), (200 if h.get("ok") else 503)


@app.route("/api/state")
@login_required
def state():
    return jsonify(bot.state())


@app.route("/api/control", methods=["POST"])
@login_required
def control():
    data = request.get_json(force=True, silent=True) or {}
    action = data.get("action")
    if action == "pause":
        with bot.lock:
            bot.running = False
            bot.log("Simulation PAUSED from dashboard")
        return jsonify({"ok": True, "running": False})
    if action == "start":
        with bot.lock:
            bot.running = True
            if bot.halted and data.get("clear_halt"):
                bot.halted = False
                bot.halt_reason = ""
                bot.peak_equity = bot.wallet.equity(bot.prices)
                bot.day_start_equity = bot.wallet.equity(bot.prices)
            bot.log("Simulation STARTED/RESUMED from dashboard")
        return jsonify({"ok": True, "running": True})
    if action == "reset":
        if getattr(bot, "live", None) is not None and bot.live.cfg.get("enabled"):
            return jsonify({"ok": False, "error": "halt + disable live trading before resetting paper"}), 400
        cash = float(data.get("starting_cash", 500.0))
        bot.reset(cash)
        _delete_state("dip_state.json")
        return jsonify({"ok": True})
    return jsonify({"ok": False, "error": "unknown action"}), 400


@app.route("/api/preset", methods=["POST"])
@login_required
def preset():
    data = request.get_json(force=True, silent=True) or {}
    ok = bot.set_preset(data.get("preset", ""))
    return jsonify({"ok": ok})


@app.route("/api/config", methods=["POST"])
@login_required
def config():
    data = request.get_json(force=True, silent=True) or {}
    bot.update_live_params(data)
    return jsonify({"ok": True})


@app.route("/api/manual", methods=["POST"])
@login_required
def manual():
    data = request.get_json(force=True, silent=True) or {}
    tr, msg = bot.manual_trade(data.get("asset", "SOL"),
                               data.get("side", "buy"),
                               float(data.get("usd", 10)))
    return jsonify({"ok": tr is not None, "trade": tr, "msg": msg})


@app.route("/api/live", methods=["GET"])
@login_required
def live_status():
    if getattr(bot, "live", None) is None:
        return jsonify({"available": False})
    return jsonify(bot.live.status())


@app.route("/api/live/settings", methods=["POST"])
@login_required
def live_settings():
    if getattr(bot, "live", None) is None:
        return jsonify({"ok": False, "error": "live engine unavailable"}), 400
    data = request.get_json(force=True, silent=True) or {}
    return jsonify(bot.live.update_settings(data))


@app.route("/api/live/arm", methods=["POST"])
@login_required
def live_arm():
    if getattr(bot, "live", None) is None:
        return jsonify({"ok": False, "error": "live engine unavailable"}), 400
    return jsonify(bot.live.arm())


@app.route("/api/live/halt", methods=["POST"])
@login_required
def live_halt():
    if getattr(bot, "live", None) is None:
        return jsonify({"ok": False, "error": "live engine unavailable"}), 400
    data = request.get_json(force=True, silent=True) or {}
    return jsonify(bot.live.disarm(data.get("reason", "manual halt")))


@app.route("/api/live/mark", methods=["POST"])
@login_required
def live_mark():
    if getattr(bot, "live", None) is None:
        return jsonify({"ok": False, "error": "live engine unavailable"}), 400
    return jsonify(bot.live.mark_start())


@app.route("/api/backtest")
@login_required
def backtest():
    days = int(request.args.get("days", 30))
    return jsonify(bot.backtest(days))


@app.route("/api/diag")
@login_required
def diag():
    """VPS debugging: live-test every price source from this server."""
    f = PriceFeed(bot.assets)
    tests = {}
    for name, fn in [("binance", f._from_binance), ("kraken", f._from_kraken),
                     ("coinbase", f._from_coinbase), ("coingecko", f._from_coingecko)]:
        t0 = time.time()
        try:
            r = fn()
            ms = int((time.time() - t0) * 1000)
            if r:
                tests[name] = {"ok": True, "ms": ms,
                               "sample": {a: r[a] for a in list(r)[:3]}}
            else:
                tests[name] = {"ok": False, "ms": ms, "error": f.errors.get(name)}
        except Exception as e:
            tests[name] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    feed = bot.feed
    out = {
        "bot_feed": {"source": feed.source, "live": feed.live,
                     "last_ok_ago_sec": round(time.time() - feed.last_ok_ts, 1)
                     if feed.last_ok_ts else None,
                     "errors": feed.errors,
                     "cooldowns": {k: max(0, round(v - time.time(), 1))
                                   for k, v in feed._cooldown.items()}},
        "tests": tests,
        "hint": "If all tests fail, the VPS has no outbound internet access (firewall/DNS). "
                "If only some fail, the bot uses whichever works.",
    }
    out["loop"] = {"thread_alive": any(t.name == "dipbot-loop" and t.is_alive()
                             for t in threading.enumerate()),
                   "running": bot.running, "halted": bot.halted,
                   "halt_reason": bot.halt_reason, "ticks": bot.tick_count,
                   "last_tick_ago_sec": round(time.time() - bot.last_tick_ts, 1)
                   if bot.last_tick_ts else None,
                   "tick_interval_sec": bot.cfg.get("tick_interval_sec", 5)}
    out["live"] = bot.live.status() if getattr(bot, "live", None) else {"available": False}
    return jsonify(out)


# ---------------- persistence + loops ----------------
def _save_all():
    try:
        with bot.lock:
            bot.save_state()
    except Exception:
        pass


def _delete_state(name: str):
    try:
        os.remove(os.path.join(DATA, name))
    except OSError:
        pass


def _on_shutdown(signum, frame):
    _save_all()
    os._exit(0)


signal.signal(signal.SIGTERM, _on_shutdown)
signal.signal(signal.SIGINT, _on_shutdown)


def loop():
    n = 0
    while True:
        try:
            interval = bot.cfg.get("tick_interval_sec", 5)
            time.sleep(max(2, int(interval)))
            bot.tick()
            n += 1
            if getattr(bot, "live", None) is not None:
                try:
                    bot.live.tick(bot.prices)
                except Exception as le:
                    # a live-engine fault must never kill the paper loop
                    try:
                        bot.log(f"live tick error: {le}", "error")
                    except Exception:
                        pass
            if n % 50 == 1:
                bot.log(f"heartbeat: tick {bot.tick_count} (loop alive)")
            if n % 4 == 0:
                with bot.lock:
                    bot.save_state()
        except Exception as e:
            try:
                bot.log(f"loop error: {e}", "error")
            except Exception:
                pass
            time.sleep(5)


threading.Thread(target=loop, daemon=True, name="dipbot-loop").start()

# Watchdog: alerts on crash / halt / repeated RPC failure / stuck position.
_alerter = AlertManager(log_fn=lambda m, lvl="warn": bot.log(m, lvl))
_watchdog = Watchdog(bot, _alerter, kill_switch_path=KILL_SWITCH_PATH)
_watchdog.start()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 62500))
    print(f"\n  🤖 Crypto dip-bot PAPER → http://0.0.0.0:{port}")
    if getattr(bot, "live", None) is not None and bot.live.cfg.get("enabled"):
        print(f"  🟡 Solana live engine CONFIGURED (dryrun={bot.live.cfg.get('dryrun')}) — press Arm in dashboard to trade")
    print(f"  🔐 Login required: user '{ADMIN_USER}' (from {_CREDS_SRC})")
    if _GENERATED_CREDS:
        print(f"  🔑 First-boot password: {_GENERATED_CREDS[1]}  (also saved to data/.admin_pass)")
        print("     → create a .env with your own ADMIN_USER/ADMIN_PASS to replace it.")
    print(f"  🥷 UA gate: {'ON — UA must be exactly: ' + REQUIRE_UA if ENFORCE_UA else 'OFF'}")
    print()
    app.run(host="0.0.0.0", port=port, threaded=True)
