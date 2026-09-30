"""Unit tests for the Solana RPC layer: retry / backoff / failover semantics.

These mock the HTTP session so no network is touched. The critical property
under test is that a JSON-RPC *error object* (a rejected transaction) is raised
immediately and NEVER retried, while transient transport failures are retried
with backoff.
"""

from __future__ import annotations

import pytest

import solana_wallet as sw


class _Resp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text

    def json(self):
        return self._payload


class _FakeSession:
    """Records calls and replays a scripted list of responses/exceptions."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    def post(self, *a, **kw):
        self.calls += 1
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture()
def no_sleep(monkeypatch):
    monkeypatch.setattr(sw.time, "sleep", lambda *_: None)


def _install(monkeypatch, session):
    monkeypatch.setattr(sw, "_get_session", lambda: session)


def test_rpc_success(monkeypatch, no_sleep):
    _install(monkeypatch, _FakeSession([_Resp(200, {"result": {"ok": 1}})]))
    assert sw.rpc_call("http://x", "getBalance", ["addr"]) == {"ok": 1}


def test_rpc_retries_on_429_then_succeeds(monkeypatch, no_sleep):
    sess = _FakeSession([_Resp(429), _Resp(200, {"result": 42})])
    _install(monkeypatch, sess)
    assert sw.rpc_call("http://x", "getBalance", ["addr"], retries=3) == 42
    assert sess.calls == 2


def test_rpc_retries_on_5xx(monkeypatch, no_sleep):
    sess = _FakeSession([_Resp(503), _Resp(200, {"result": 7})])
    _install(monkeypatch, sess)
    assert sw.rpc_call("http://x", "getBalance", ["addr"], retries=3) == 7


def test_rpc_retries_on_network_error(monkeypatch, no_sleep):
    sess = _FakeSession([ConnectionError("boom"), _Resp(200, {"result": 1})])
    _install(monkeypatch, sess)
    assert sw.rpc_call("http://x", "getBalance", ["addr"], retries=3) == 1


def test_rpc_gives_up_after_retries(monkeypatch, no_sleep):
    sess = _FakeSession([_Resp(500), _Resp(500), _Resp(500)])
    _install(monkeypatch, sess)
    with pytest.raises(RuntimeError):
        sw.rpc_call("http://x", "getBalance", ["addr"], retries=3)
    assert sess.calls == 3


def test_rpc_error_object_is_never_retried(monkeypatch, no_sleep):
    """A rejected transaction (JSON-RPC error) must raise immediately."""
    sess = _FakeSession([_Resp(200, {"error": {"code": -32000, "message": "tx rejected"}})])
    _install(monkeypatch, sess)
    with pytest.raises(RuntimeError):
        sw.rpc_call("http://x", "sendRawTransaction", ["b64"], retries=3)
    assert sess.calls == 1  # NOT retried -> no double-send


def test_rpc_4xx_client_error_not_retried(monkeypatch, no_sleep):
    sess = _FakeSession([_Resp(400, text="bad request")])
    _install(monkeypatch, sess)
    with pytest.raises(RuntimeError):
        sw.rpc_call("http://x", "getBalance", ["addr"], retries=3)
    assert sess.calls == 1


def test_get_sol_balance_converts_lamports(monkeypatch, no_sleep):
    _install(monkeypatch, _FakeSession([_Resp(200, {"result": {"value": 2_000_000_000}})]))
    assert sw.get_sol_balance("http://x", "addr") == 2.0


def test_get_token_balance_sums_accounts(monkeypatch, no_sleep):
    payload = {"result": {"value": [
        {"account": {"data": {"parsed": {"info": {"tokenAmount": {"uiAmount": 1.5}}}}}},
        {"account": {"data": {"parsed": {"info": {"tokenAmount": {"uiAmount": 2.5}}}}}},
    ]}}
    _install(monkeypatch, _FakeSession([_Resp(200, payload)]))
    assert sw.get_token_balance("http://x", "addr", "mint") == 4.0


def test_get_token_balance_falls_back_to_raw(monkeypatch, no_sleep):
    """jsonParsed shape missing -> fall back to getTokenAccountBalance."""
    parsed = {"result": {"value": [
        {"pubkey": "acct1", "account": {"data": {"parsed": {"info": {}}}}},
    ]}}
    raw = {"result": {"value": {"uiAmount": 3.0}}}
    _install(monkeypatch, _FakeSession([_Resp(200, parsed), _Resp(200, raw)]))
    assert sw.get_token_balance("http://x", "addr", "mint") == 3.0


def test_get_balances_never_raises(monkeypatch, no_sleep):
    _install(monkeypatch, _FakeSession([ConnectionError("down")] * 5))
    assert sw.get_balances("http://x", "addr", {"SOL": "mint"}) == {}


def test_load_secret_prefers_env(monkeypatch):
    monkeypatch.setenv("SOLANA_PRIVATE_KEY", "  abc123  ")
    assert sw.load_secret() == "abc123"


def test_load_secret_empty_when_unset(monkeypatch):
    monkeypatch.delenv("SOLANA_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("SOLANA_KEYFILE", raising=False)
    assert sw.load_secret() == ""


def test_load_keypair_rejects_seed_phrase(monkeypatch):
    monkeypatch.setenv("SOLANA_PRIVATE_KEY", " ".join(["word"] * 12))
    with pytest.raises(RuntimeError):
        sw.load_keypair()


def test_load_keypair_raises_when_unset(monkeypatch):
    monkeypatch.delenv("SOLANA_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("SOLANA_KEYFILE", raising=False)
    with pytest.raises(RuntimeError):
        sw.load_keypair()
