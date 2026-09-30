"""Unit tests for crash-safe JSON persistence."""

from __future__ import annotations

import os

from persist import atomic_load, atomic_save


def test_atomic_save_and_load_roundtrip(tmp_path):
    p = str(tmp_path / "state.json")
    atomic_save(p, {"a": 1, "b": [1, 2, 3]})
    assert atomic_load(p) == {"a": 1, "b": [1, 2, 3]}


def test_atomic_save_creates_parent_dirs(tmp_path):
    p = str(tmp_path / "nested" / "deep" / "state.json")
    atomic_save(p, {"ok": True})
    assert os.path.exists(p)


def test_atomic_load_missing_returns_none(tmp_path):
    assert atomic_load(str(tmp_path / "nope.json")) is None


def test_atomic_load_corrupt_returns_none(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not valid json")
    assert atomic_load(str(p)) is None


def test_atomic_save_leaves_no_temp_files(tmp_path):
    p = str(tmp_path / "state.json")
    atomic_save(p, {"x": 1})
    leftovers = [f for f in os.listdir(tmp_path) if f.startswith(".state-")]
    assert leftovers == []


def test_atomic_save_overwrites_atomically(tmp_path):
    p = str(tmp_path / "state.json")
    atomic_save(p, {"v": 1})
    atomic_save(p, {"v": 2})
    assert atomic_load(p) == {"v": 2}
