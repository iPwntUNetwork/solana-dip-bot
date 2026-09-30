"""Live price feed for the bot's coin universe with 4-source failover.

Priority: Binance Vision -> Kraken -> Coinbase -> CoinGecko.
If ALL sources fail, the feed holds the last live price and reports
live=False so the bot pauses trading instead of filling on fake prices.
Synthetic prices are only ever used before the first live tick, and are
clearly flagged (trading stays paused until a live tick arrives).

Per-source errors are recorded in self.errors and exposed via /api/diag
and /api/state so VPS deploys can be debugged remotely.

Last live prices persist to disk so restarts resume near reality.
"""

from __future__ import annotations
import json
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional

try:
    import requests
except ImportError:
    requests = None

BINANCE_SYMBOLS = {
    "SOL": "SOLUSDT", "SUI": "SUIUSDT", "DOGE": "DOGEUSDT",
    "SHIB": "SHIBUSDT", "PEPE": "PEPEUSDT",
    "WIF": "WIFUSDT", "XRP": "XRPUSDT",
    "JUP": "JUPUSDT", "BONK": "BONKUSDT",
}
COINGECKO_IDS = {
    "SOL": "solana", "SUI": "sui", "DOGE": "dogecoin",
    "SHIB": "shiba-inu", "PEPE": "pepe",
    "WIF": "dogwifcoin", "XRP": "ripple",
    "JUP": "jupiter-exchange-solana", "BONK": "bonk",
}
KRAKEN_PAIRS = {
    "SOL": "SOLUSD", "SUI": "SUIUSD", "DOGE": "DOGEUSD",
    "SHIB": "SHIBUSD", "PEPE": "PEPEUSD",
    "WIF": "WIFUSD", "XRP": "XRPUSD",
    "JUP": "JUPUSD", "BONK": "BONKUSD",
}
COINBASE_PAIRS = {
    "SOL": "SOL-USD", "SUI": "SUI-USD", "DOGE": "DOGE-USD",
    "SHIB": "SHIB-USD", "PEPE": "PEPE-USD",
    "WIF": "WIF-USD", "XRP": "XRP-USD",
    "JUP": "JUP-USD", "BONK": "BONK-USD",
}
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
LAST_PX_FILE = os.path.join(DATA_DIR, "last_prices.json")
DEFAULT_PRICES = {
    "SOL": 122.0, "SUI": 1.20, "DOGE": 0.097, "SHIB": 0.0000059,
    "PEPE": 0.0000044, "WIF": 0.245, "XRP": 1.54,
    "JUP": 0.33, "BONK": 0.0000039,
}


class PriceFeed:
    def __init__(self, assets: List[str] = None):
        self.assets = assets or list(BINANCE_SYMBOLS)
        self.last: Dict[str, float] = {a: DEFAULT_PRICES.get(a, 1.0) for a in self.assets}
        try:
            if os.path.exists(LAST_PX_FILE):
                with open(LAST_PX_FILE) as f:
                    saved = json.load(f)
                for a in self.last:
                    if a in saved and saved[a] > 0:
                        self.last[a] = float(saved[a])
        except Exception:
            pass
        self.source = "init"
        self.live = False
        self.last_ok_ts = 0.0
        self.errors: Dict[str, str] = {}
        self._fail_count = 0
        self._offline_until = 0.0
        self._cooldown: Dict[str, float] = {}
        self.session = requests.Session() if requests else None

    # ---------------- spot ----------------
    def get_prices(self) -> Dict[str, float]:
        """Return {ASSET: px}. Never raises; always returns something."""
        if time.time() < self._offline_until:
            return self._hold("backing off, retrying shortly")
        px = None
        if not self._skip("binance"):
            px = self._from_binance()
        if px is None and not self._skip("kraken"):
            px = self._from_kraken()
        if px is None and not self._skip("coinbase"):
            px = self._from_coinbase()
        if px is None and not self._skip("coingecko"):
            px = self._from_coingecko()
        if px:
            self.live = True
            self._fail_count = 0
            self.last.update(px)
            self.last_ok_ts = time.time()
            self._persist()
            return dict(self.last)
        self._fail_count += 1
        if self._fail_count >= 2:
            self._offline_until = time.time() + 45  # don't hammer a dead network
        return self._hold("all sources unreachable")

    def _hold(self, why: str) -> Dict[str, float]:
        self.live = False
        if self.last_ok_ts > 0:
            self.source = f"STALE — holding last live prices ({why}; trading paused)"
            return dict(self.last)
        self.source = f"SIMULATED — no live feed yet ({why}; trading paused)"
        for a in self.last:
            drift = random.gauss(0, 0.0018)
            wave = 0.0
            if random.random() < 0.06:
                wave = random.choice([-0.012, -0.008, 0.008, 0.012])
            self.last[a] = max(self.last[a] * (1 + drift + wave), 1e-10)
        return dict(self.last)

    def _skip(self, name: str) -> bool:
        return time.time() < self._cooldown.get(name, 0)

    def _cool(self, name: str, secs: int = 120):
        self._cooldown[name] = time.time() + secs

    def _fail(self, name: str, msg: str, cool_secs: int = 120):
        self.errors[name] = msg[:180]
        self._cool(name, cool_secs)

    def _sane(self, out: dict, name: str) -> bool:
        """Reject a source that disagrees violently with last live prices.

        A source returning one asset >50% from its fresh last-known price is
        treated as poisoned (happened: Coinbase JUP 1000x off) so the feed
        fails over instead of filling trades on fake data. Relaxes after 5
        min stale so real regime changes still get through.
        """
        if not out or self.last_ok_ts <= 0 or time.time() - self.last_ok_ts > 300:
            return True
        for a, v in out.items():
            last = self.last.get(a, 0)
            if last > 0 and v > 0 and abs(v / last - 1) > 0.5:
                self._fail(name, f"{a} ${v:.6g} >50% from last live ${last:.6g} — possible bad data", 120)
                return False
        return True

    def _persist(self):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(LAST_PX_FILE, "w") as f:
                json.dump(self.last, f)
        except Exception:
            pass

    def _from_binance(self) -> Optional[Dict[str, float]]:
        if not self.session:
            self._fail("binance", "requests library not installed", 300)
            return None
        syms = [BINANCE_SYMBOLS[a] for a in self.assets if a in BINANCE_SYMBOLS]
        last_err = "unknown"
        for host in ("https://data-api.binance.vision", "https://api.binance.com"):
            try:
                r = self.session.get(f"{host}/api/v3/ticker/price",
                                     params={"symbols": json.dumps(syms)}, timeout=6)
                if r.status_code != 200:
                    last_err = f"{host} HTTP {r.status_code}: {r.text[:100]}"
                    continue
                out = {}
                for row in r.json():
                    for asset, sym in BINANCE_SYMBOLS.items():
                        if row.get("symbol") == sym:
                            out[asset] = float(row["price"])
                if any(a not in out for a in self.assets if a in BINANCE_SYMBOLS):
                    last_err = f"{host} missing symbols in response"
                    continue
                self.source = "binance-spot-live"
                self.errors.pop("binance", None)
                if not self._sane(out, "binance"):
                    return None
                return out
            except Exception as e:
                last_err = f"{host} {type(e).__name__}: {e}"
                continue
        self._fail("binance", last_err)
        return None

    def _from_kraken(self) -> Optional[Dict[str, float]]:
        if not requests:
            self._fail("kraken", "requests library not installed", 300)
            return None
        try:
            pairs = {a: KRAKEN_PAIRS[a] for a in self.assets}

            def one(a):
                r = requests.get("https://api.kraken.com/0/public/Ticker",
                                 params={"pair": pairs[a]}, timeout=5)
                j = r.json()
                if j.get("error") or not j.get("result"):
                    raise ValueError(f"kraken error: {j.get('error')}")
                return a, float(next(iter(j["result"].values()))["c"][0])

            with ThreadPoolExecutor(max_workers=len(self.assets)) as ex:
                out = dict(ex.map(one, self.assets))
            self.source = "kraken-live"
            self.errors.pop("kraken", None)
            if not self._sane(out, "kraken"):
                return None
            return out
        except Exception as e:
            self._fail("kraken", f"{type(e).__name__}: {e}")
            return None

    def _from_coinbase(self) -> Optional[Dict[str, float]]:
        if not requests:
            self._fail("coinbase", "requests library not installed", 300)
            return None
        try:
            pairs = {a: COINBASE_PAIRS[a] for a in self.assets}

            def one(a):
                r = requests.get(f"https://api.coinbase.com/v2/prices/{pairs[a]}/spot",
                                 timeout=5)
                if r.status_code != 200:
                    raise ValueError(f"HTTP {r.status_code} for {pairs[a]}")
                return a, float(r.json()["data"]["amount"])

            with ThreadPoolExecutor(max_workers=len(self.assets)) as ex:
                out = dict(ex.map(one, self.assets))
            self.source = "coinbase-live"
            self.errors.pop("coinbase", None)
            if not self._sane(out, "coinbase"):
                return None
            return out
        except Exception as e:
            self._fail("coinbase", f"{type(e).__name__}: {e}")
            return None

    def _from_coingecko(self) -> Optional[Dict[str, float]]:
        if not self.session:
            self._fail("coingecko", "requests library not installed", 300)
            return None
        try:
            ids = ",".join(COINGECKO_IDS[a] for a in self.assets if a in COINGECKO_IDS)
            r = self.session.get(
                "https://api.coingecko.com/api/v3/simple/price",
                params={"ids": ids, "vs_currencies": "usd"}, timeout=10)
            if r.status_code == 429:
                self._fail("coingecko", "rate limited (HTTP 429) — free quota exceeded, backing off", 180)
                return None
            if r.status_code != 200:
                self._fail("coingecko", f"HTTP {r.status_code}: {r.text[:100]}", 60)
                return None
            j = r.json()
            out = {}
            for a in self.assets:
                cid = COINGECKO_IDS.get(a)
                if cid in j and "usd" in j[cid]:
                    out[a] = float(j[cid]["usd"])
            if len(out) != len(self.assets):
                self._fail("coingecko", "missing coins in response", 60)
                return None
            self.source = "coingecko-live"
            self.errors.pop("coingecko", None)
            if not self._sane(out, "coingecko"):
                return None
            return out
        except Exception as e:
            self._fail("coingecko", f"{type(e).__name__}: {e}", 60)
            return None

    # ---------------- history (warmup + backtest) ----------------
    def get_klines(self, asset: str, interval: str = "1m",
                   limit: int = 200) -> List[float]:
        """Return list of close prices (oldest -> newest). Empty list on failure."""
        if not self.session or asset not in BINANCE_SYMBOLS:
            return []
        for host in ("https://data-api.binance.vision",
                     "https://api.binance.com"):
            try:
                r = self.session.get(
                    f"{host}/api/v3/klines",
                    params={"symbol": BINANCE_SYMBOLS[asset],
                            "interval": interval, "limit": min(limit, 1000)},
                    timeout=10)
                if r.status_code == 200:
                    return [float(k[4]) for k in r.json()]
            except Exception:
                continue
        return []

    def get_history_coingecko(self, asset: str, days: int = 30) -> List[float]:
        """Past prices oldest->newest (hourly when days>1). Empty list on failure."""
        if not self.session or asset not in COINGECKO_IDS:
            return []
        try:
            r = self.session.get(
                f"https://api.coingecko.com/api/v3/coins/{COINGECKO_IDS[asset]}/market_chart",
                params={"vs_currency": "usd", "days": max(1, min(90, int(days)))},
                timeout=15)
            if r.status_code != 200:
                return []
            return [float(p[1]) for p in r.json().get("prices", []) if p[1]]
        except Exception:
            return []

    def warmup_history(self, per_asset: int = 200, assets: List[str] = None) -> Dict[str, List[float]]:
        hist = {}
        for a in (assets or self.assets):
            if a not in BINANCE_SYMBOLS:
                continue
            closes = self.get_klines(a, "1m", per_asset)
            if len(closes) < 50:  # Binance blocked? use CoinGecko past prices
                cg = self.get_history_coingecko(a, days=2)
                if len(cg) >= 50:
                    closes = cg[-per_asset:]
            hist[a] = closes if closes else [self.last.get(a, 1.0)] * 30
        return hist
