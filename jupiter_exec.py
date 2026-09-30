"""Jupiter swap execution on Solana mainnet (quotes -> sign locally -> broadcast).

Flow per trade: quote() -> build_swap() -> sign bytes locally with the
self-custody key -> broadcast via our own RPC. The key never leaves the VPS.
"""

from __future__ import annotations

import base64
import os
from typing import Dict, Optional

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

JUP_BASE = "https://api.jup.ag/swap/v1"

# Verified on-chain (supply + routability checks, Oct 2026):
#   WIF 998.8M (6dp) · JUP 6.86B (6dp) · BONK 87.99T (5dp)
MINTS = {
    "SOL": "So11111111111111111111111111111111111111112",
    "WIF": "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm",
    "JUP": "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN",
    "BONK": "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263",
}
DECIMALS = {"SOL": 9, "WIF": 6, "JUP": 6, "BONK": 5}


class JupiterError(RuntimeError):
    pass


class JupiterExec:
    def __init__(self, api_base: str = None, api_key: str = None):
        self.base = (api_base or os.environ.get("JUP_API_BASE", JUP_BASE)).rstrip("/")
        self.key = api_key or os.environ.get("JUP_API_KEY", "") or ""
        self.session = requests.Session() if requests else None

    def _headers(self) -> dict:
        h = {"User-Agent": "dipbot/1.0"}
        if self.key:
            h["x-api-key"] = self.key
        return h

    def quote(self, in_asset: str, out_asset: str, in_amount_base: int,
              slippage_bps: int = 100) -> dict:
        """Get a swap quote. Raises JupiterError when unroutable."""
        if self.session is None:
            raise JupiterError("requests library not installed")
        if in_amount_base <= 0:
            raise JupiterError("quote amount must be positive")
        r = self.session.get(
            f"{self.base}/quote",
            params={"inputMint": MINTS[in_asset], "outputMint": MINTS[out_asset],
                    "amount": int(in_amount_base), "slippageBps": int(slippage_bps),
                    "restrictIntermediateTokens": "true"},
            headers=self._headers(), timeout=15)
        if r.status_code != 200:
            raise JupiterError(f"quote HTTP {r.status_code}: {r.text[:160]}")
        q = r.json()
        try:
            if int(q.get("outAmount") or 0) <= 0:
                raise JupiterError(f"no route {in_asset}->{out_asset} for that size")
        except (TypeError, ValueError):
            raise JupiterError(f"bad quote response: {str(q)[:160]}")
        return q

    def build_swap(self, quote_resp: dict, user_pubkey: str,
                   max_priority_lamports: int = 1_000_000,
                   priority_level: str = "high") -> bytes:
        """Build the swap tx via Jupiter. Returns SIGNED-READY bytes (unsigned)."""
        r = self.session.post(
            f"{self.base}/swap",
            json={"quoteResponse": quote_resp, "userPublicKey": user_pubkey,
                  "wrapAndUnwrapSol": True, "dynamicComputeUnitLimit": True,
                  "prioritizationFeeLamports": {
                      "priorityLevelWithMaxLamports": {
                          "maxLamports": int(max_priority_lamports),
                          "priorityLevel": priority_level}}},
            headers={**self._headers(), "Content-Type": "application/json"},
            timeout=20)
        if r.status_code != 200:
            raise JupiterError(f"swap-build HTTP {r.status_code}: {r.text[:160]}")
        raw_b64 = (r.json() or {}).get("swapTransaction")
        if not raw_b64:
            raise JupiterError("swap-build returned no transaction")
        return base64.b64decode(raw_b64)

    @staticmethod
    def sign_versioned(unsigned_tx_bytes: bytes, keypair) -> bytes:
        """Sign a Jupiter versioned tx locally. Returns serialized signed bytes."""
        from solders.transaction import VersionedTransaction
        raw = VersionedTransaction.from_bytes(unsigned_tx_bytes)
        signed = VersionedTransaction(raw.message, [keypair])
        blob = bytes(signed)
        # round-trip sanity: signatures present, message intact
        back = VersionedTransaction.from_bytes(blob)
        if not back.signatures or all(s == back.signatures[0].default() for s in back.signatures):
            raise JupiterError("signing produced no signature")
        if bytes(back.message) != bytes(raw.message):
            raise JupiterError("signing altered the transaction message")
        return blob

    @staticmethod
    def to_base(usd: float, price: float, decimals: int) -> int:
        if price <= 0:
            return 0
        return int(usd / price * (10 ** decimals))

    @staticmethod
    def to_ui(base_amount: int, decimals: int) -> float:
        return int(base_amount) / (10 ** decimals)

    @staticmethod
    def implied_out_price(quote_resp: dict, in_asset: str, out_asset: str,
                          in_feed_px: float) -> float:
        """Implied USD price of the OUTPUT token from the quote + input feed price."""
        in_ui = JupiterExec.to_ui(int(quote_resp["inAmount"]), DECIMALS[in_asset])
        out_ui = JupiterExec.to_ui(int(quote_resp["outAmount"]), DECIMALS[out_asset])
        if in_ui <= 0 or out_ui <= 0 or in_feed_px <= 0:
            return 0.0
        return in_ui * in_feed_px / out_ui
