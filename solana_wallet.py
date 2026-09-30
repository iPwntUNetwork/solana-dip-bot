"""Self-custody Solana wallet helpers (mainnet-beta).

Design notes:
- Reads + broadcasts go over plain JSON-RPC (requests) so balance/sweep logic
  never depends on solana-py API churn. The `solders` package (bundled with
  the `solana` pip package) is used ONLY for key handling + signing.
- The private key is loaded from env/file, used in memory, and NEVER logged.
- All functions here are side-effect free except broadcast() / transfer_sol().
"""

from __future__ import annotations

import base64
import os
import threading
import time
from typing import Dict, Optional, Tuple

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

_session = None
_session_lock = threading.Lock()


def _get_session():
    """Reuse one HTTP session (connection pooling) across RPC calls."""
    global _session
    if requests is None:
        raise RuntimeError("requests library not installed")
    if _session is None:
        with _session_lock:
            if _session is None:
                _session = requests.Session()
    return _session


def _solders():
    """Import solders lazily so paper mode never needs it installed."""
    from solders.keypair import Keypair  # noqa: F401
    from solders.pubkey import Pubkey  # noqa: F401
    from solders.transaction import VersionedTransaction  # noqa: F401
    import solders.system_program as _sp  # noqa: F401
    import solders.message as _msg  # noqa: F401
    import solders.transaction as _tx  # noqa: F401
    import solders.hash as _hash  # noqa: F401
    return _sp, _msg, _tx, _hash


def load_secret() -> str:
    """Return the base58 private key from env (or keyfile). Empty string if unset."""
    s = (os.environ.get("SOLANA_PRIVATE_KEY", "") or "").strip()
    if s:
        return s
    kf = (os.environ.get("SOLANA_KEYFILE", "") or "").strip()
    if kf and os.path.exists(kf):
        with open(kf) as f:
            return f.read().strip()
    return ""


def load_keypair():
    """Build a solders Keypair from the configured secret. Raises on any problem."""
    from solders.keypair import Keypair
    secret = load_secret()
    if not secret:
        raise RuntimeError("no Solana key configured (set SOLANA_PRIVATE_KEY)")
    parts = secret.split()
    if len(parts) == 12 or len(parts) == 24:
        raise RuntimeError("seed PHRASE detected — paste the base58 PRIVATE KEY, not the recovery phrase")
    try:
        return Keypair.from_base58_string(secret)
    except Exception:
        # maybe a JSON array of 64 ints (solana-cli id.json format)?
        import json
        try:
            arr = json.loads(secret)
            if isinstance(arr, list) and len(arr) == 64:
                return Keypair.from_bytes(bytes(arr))
        except Exception:
            pass
        raise RuntimeError("SOLANA_PRIVATE_KEY is not a valid base58 secret key")


def rpc_call(rpc_url: str, method: str, params=None, timeout: int = 20,
             retries: int = 3) -> dict:
    """JSON-RPC with bounded retry + exponential backoff on TRANSIENT failures.

    Retries only on network errors / timeouts / HTTP 429 / HTTP 5xx. A JSON-RPC
    error object (e.g. a rejected transaction) is raised immediately and never
    retried, so a broadcast is never silently re-sent.
    """
    if requests is None:
        raise RuntimeError("requests library not installed")
    payload = {"jsonrpc": "2.0", "id": 1, "method": method,
               "params": params or []}
    last = None
    for attempt in range(max(1, retries)):
        try:
            r = _get_session().post(rpc_url, json=payload, timeout=timeout)
            if r.status_code == 429 or 500 <= r.status_code < 600:
                last = RuntimeError(f"RPC {method}: HTTP {r.status_code}")
                time.sleep(min(2 ** attempt, 8))
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"RPC {method}: HTTP {r.status_code}: {r.text[:120]}")
            j = r.json()
            if j.get("error"):
                raise RuntimeError(f"RPC {method}: {j['error']}")
            return j["result"]
        except RuntimeError:
            raise
        except Exception as e:  # network / timeout / JSON decode
            last = e
            time.sleep(min(2 ** attempt, 8))
    raise RuntimeError(f"RPC {method} failed after {retries} attempts: {last}")


def get_sol_balance(rpc_url: str, address: str) -> float:
    """SOL balance (ui units, float)."""
    lamports = rpc_call(rpc_url, "getBalance", [address])["value"]
    return lamports / 1_000_000_000


def get_token_balance(rpc_url: str, address: str, mint: str) -> float:
    """SPL token balance in ui units (0.0 when no token account exists yet)."""
    res = rpc_call(rpc_url, "getTokenAccountsByOwner",
                   [address, {"mint": mint}, {"encoding": "jsonParsed"}])
    total = 0.0
    accounts = res.get("value", []) or []
    for acct in accounts:
        info = ((acct.get("account") or {}).get("data") or {}).get("parsed", {}).get("info", {})
        ta = info.get("tokenAmount") or {}
        try:
            total += float(ta.get("uiAmount") or 0)
        except (TypeError, ValueError):
            pass
    if total == 0.0 and accounts:
        # jsonParsed shape changed / missing -> fall back to the raw balance call
        # so a real holding is never mis-read as zero (which would block exits).
        for acct in accounts:
            pub = acct.get("pubkey")
            if not pub:
                continue
            try:
                v = rpc_call(rpc_url, "getTokenAccountBalance", [pub])
                total += float((v.get("value") or {}).get("uiAmount") or 0)
            except Exception:
                pass
    return total


def get_balances(rpc_url: str, address: str, mints: Dict[str, str]) -> Dict[str, float]:
    """{asset: ui_balance} including 'SOL'. Never raises (returns {} on RPC failure)."""
    try:
        out = {"SOL": get_sol_balance(rpc_url, address)}
        for asset, mint in mints.items():
            if asset == "SOL":
                continue
            out[asset] = get_token_balance(rpc_url, address, mint)
        return out
    except Exception:
        return {}


def get_latest_blockhash(rpc_url: str) -> Tuple[str, int]:
    res = rpc_call(rpc_url, "getLatestBlockhash", [{"commitment": "confirmed"}])
    v = res["value"]
    return v["blockhash"], int(v["lastValidBlockHeight"])


def build_transfer(keypair, dest_address: str, lamports: int, blockhash: str) -> bytes:
    """Build + sign a legacy SOL transfer. Returns serialized bytes (NOT broadcast)."""
    from solders.pubkey import Pubkey
    from solders.system_program import transfer, TransferParams
    from solders.message import Message
    from solders.transaction import Transaction
    from solders.hash import Hash
    if lamports <= 0:
        raise ValueError("transfer amount must be positive")
    ix = transfer(TransferParams(from_pubkey=keypair.pubkey(),
                                 to_pubkey=Pubkey.from_string(dest_address),
                                 lamports=int(lamports)))
    msg = Message([ix], keypair.pubkey())
    tx = Transaction([keypair], msg, Hash.from_string(blockhash))
    return bytes(tx)


def broadcast(rpc_url: str, serialized_tx: bytes, timeout: int = 20) -> str:
    """Broadcast signed tx bytes. Returns signature. Raises on rejection."""
    b64 = base64.b64encode(serialized_tx).decode()
    sig = rpc_call(rpc_url, "sendRawTransaction",
                   [b64, {"encoding": "base64",
                           "skipPreflight": False,
                           "preflightCommitment": "confirmed",
                           "maxRetries": 3}],
                   timeout=timeout)
    if not isinstance(sig, str):
        raise RuntimeError(f"sendRawTransaction rejected: {sig}")
    return sig


def wait_confirmed(rpc_url: str, signature: str, timeout: int = 60,
                   last_valid_block_height: int = 0) -> bool:
    """Poll until confirmed/finalized or timeout. Returns True if landed OK.

    If last_valid_block_height is given and the chain has moved past it while
    the signature is still unknown, the tx can never land -> return False early
    instead of burning the full timeout.
    """
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            res = rpc_call(rpc_url, "getSignatureStatuses", [[signature]],
                           timeout=10)
            st = (res.get("value") or [None])[0]
            if st and st.get("confirmationStatus") in ("confirmed", "finalized"):
                return st.get("err") is None
            if last_valid_block_height:
                try:
                    h = rpc_call(rpc_url, "getBlockHeight", [], timeout=10)
                    if int(h) > int(last_valid_block_height):
                        return False
                except Exception:
                    pass
        except Exception:
            pass
        time.sleep(3)
    return False


def transfer_sol(rpc_url: str, keypair, dest_address: str, lamports: int,
                 timeout: int = 90) -> Optional[str]:
    """Build, sign, broadcast + confirm a SOL transfer. Returns sig or None."""
    blockhash, last_valid = get_latest_blockhash(rpc_url)
    raw = build_transfer(keypair, dest_address, lamports, blockhash)
    sig = broadcast(rpc_url, raw)
    return sig if wait_confirmed(rpc_url, sig, timeout=timeout,
                                 last_valid_block_height=last_valid) else None
