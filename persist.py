"""Crash-safe JSON state persistence.

Writes go to a temp file + atomic os.replace, so a crash or power cut can
never leave a half-written state file. Loads tolerate missing/corrupt files
by returning None (caller starts fresh).
"""

from __future__ import annotations

import json
import os
import tempfile


def atomic_save(path: str, obj) -> None:
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d or ".", prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def atomic_load(path: str):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None
