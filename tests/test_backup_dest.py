"""Phase-7 tests: BACKUP_DEST classification + Cloudflare R2 (S3) wiring.

The classification lives in ``scripts/backup_dest.py`` -- the single source of
truth used by ``scripts/backup.sh`` -- so the uploader and these tests cannot
drift apart.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "backup_dest.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("backup_dest", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    # dataclasses resolves annotations via sys.modules[cls.__module__], so the
    # module must be registered before exec_module() runs.
    sys.modules["backup_dest"] = mod
    spec.loader.exec_module(mod)
    return mod


bd = _load()


@pytest.mark.parametrize(
    ("dest", "kind"),
    [
        ("/srv/backups", "local"),
        ("backups", "local"),
        ("./backups", "local"),
        ("r2:dipbot-backups", "rclone"),
        ("b2:dipbot-backups", "rclone"),
        ("host:/srv/bk", "rclone"),
        ("backup@host:/srv/bk", "scp"),
        ("s3://dipbot-backups", "s3"),
        ("s3://dipbot-backups/host-a", "s3"),
        ("s3://dipbot-backups/host-a/nested", "s3"),
    ],
)
def test_classify(dest: str, kind: str) -> None:
    assert bd.classify(dest).kind == kind


def test_s3_target_bucket_only() -> None:
    assert bd.s3_target("s3://dipbot-backups") == "dipbot-backups"


def test_s3_target_with_prefix() -> None:
    assert bd.s3_target("s3://dipbot-backups/host-a/nested") == "dipbot-backups/host-a/nested"


def test_s3_prefix_is_stripped() -> None:
    assert bd.classify("s3://dipbot-backups/host-a/").prefix == "host-a"


@pytest.mark.parametrize("bad", ["", "   ", "s3://", "s3:///prefix-only"])
def test_invalid_dest_raises(bad: str) -> None:
    with pytest.raises(ValueError):
        bd.classify(bad)


def test_s3_target_rejects_non_s3() -> None:
    with pytest.raises(ValueError):
        bd.s3_target("r2:dipbot-backups")


def test_cli_classify() -> None:
    r = subprocess.run([sys.executable, str(SCRIPT), "classify", "s3://bkt"], capture_output=True, text=True)
    assert r.returncode == 0
    assert r.stdout.strip() == "s3"


def test_cli_s3_target() -> None:
    r = subprocess.run([sys.executable, str(SCRIPT), "s3-target", "s3://bkt/p1/p2"], capture_output=True, text=True)
    assert r.returncode == 0
    assert r.stdout.strip() == "bkt/p1/p2"


def test_cli_bad_usage_exits_2() -> None:
    r = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True)
    assert r.returncode == 2


def test_backup_script_wires_r2_support() -> None:
    """Regression guard: backup.sh must keep supporting the documented R2 path."""
    sh = (REPO / "scripts" / "backup.sh").read_text()
    for needle in (
        "BACKUP_S3_ENDPOINT",
        "BACKUP_S3_ACCESS_KEY_ID",
        "BACKUP_S3_SECRET_ACCESS_KEY",
        "provider=Cloudflare",
        "BACKUP_SKIP_VERIFY",
        "s3://",
    ):
        assert needle in sh, f"backup.sh is missing {needle}"
