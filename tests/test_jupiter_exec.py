"""Unit tests for Jupiter execution helpers (pure math + guards, no network)."""

from __future__ import annotations

import pytest

from jupiter_exec import DECIMALS, JupiterError, JupiterExec


def test_to_base_and_to_ui_roundtrip():
    base = JupiterExec.to_base(usd=2.0, price=100.0, decimals=9)
    assert base == int(2.0 / 100.0 * 10 ** 9)
    assert JupiterExec.to_ui(base, 9) == pytest.approx(0.02, rel=1e-9)


def test_to_base_zero_price_guard():
    assert JupiterExec.to_base(usd=2.0, price=0.0, decimals=9) == 0


def test_implied_out_price():
    # 0.02 SOL in at $100 -> $2; 2.0 WIF out -> $1/WIF
    q = {"inAmount": str(int(0.02 * 10 ** 9)), "outAmount": str(int(2.0 * 10 ** 6))}
    px = JupiterExec.implied_out_price(q, "SOL", "WIF", in_feed_px=100.0)
    assert px == pytest.approx(1.0, rel=1e-6)


def test_implied_out_price_bad_inputs():
    q = {"inAmount": "0", "outAmount": "0"}
    assert JupiterExec.implied_out_price(q, "SOL", "WIF", 100.0) == 0.0


def test_decimals_table_covers_mints():
    from jupiter_exec import MINTS
    for asset in MINTS:
        assert asset in DECIMALS


def test_quote_rejects_nonpositive_amount():
    j = JupiterExec()
    with pytest.raises(JupiterError):
        j.quote("SOL", "WIF", 0)
