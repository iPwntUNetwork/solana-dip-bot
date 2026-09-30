#!/usr/bin/env python3
"""Classify a BACKUP_DEST string for scripts/backup.sh.

Single source of truth for how a backup destination is interpreted, so the
shell uploader and the unit tests can never drift apart.

Kinds
-----
local   a filesystem path (absolute, or relative with no scheme)
rclone  an rclone remote, e.g. "r2:dipbot-backups" or "b2:dipbot-backups"
scp     "user@host:/path"
s3      "s3://bucket[/prefix]" -- Cloudflare R2 / any S3-compatible store

CLI (used by backup.sh)
-----------------------
  backup_dest.py classify  "<dest>"   -> prints one of: local rclone scp s3
  backup_dest.py s3-target "<dest>"   -> prints "<bucket>[/<prefix>]" (for aws-cli)
"""

from __future__ import annotations

import sys
from dataclasses import dataclass


@dataclass(frozen=True)
class Dest:
    """A parsed backup destination."""

    kind: str
    bucket: str = ""
    prefix: str = ""


def classify(dest: str) -> Dest:
    """Return the destination kind (and bucket/prefix for ``s3://``)."""
    d = (dest or "").strip()
    if not d:
        raise ValueError("empty BACKUP_DEST")

    if d.startswith("s3://"):
        rest = d[len("s3://"):]
        bucket, _, prefix = rest.partition("/")
        if not bucket:
            raise ValueError("s3:// destination is missing a bucket name")
        return Dest(kind="s3", bucket=bucket, prefix=prefix.strip("/"))

    # scp: an explicit user@host:/path (the "@" disambiguates it from rclone)
    if "@" in d and ":" in d:
        return Dest(kind="scp")

    # local: an absolute path, or anything with no "scheme:" prefix
    if d.startswith("/") or ":" not in d:
        return Dest(kind="local")

    # everything else is an rclone remote (e.g. "r2:bucket/prefix")
    return Dest(kind="rclone")


def s3_target(dest: str) -> str:
    """Return ``<bucket>[/<prefix>]`` for an ``s3://`` destination (aws-cli form)."""
    d = classify(dest)
    if d.kind != "s3":
        raise ValueError(f"not an s3:// destination: {dest!r}")
    return f"{d.bucket}/{d.prefix}" if d.prefix else d.bucket


def _main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] not in ("classify", "s3-target"):
        print("usage: backup_dest.py {classify|s3-target} <dest>", file=sys.stderr)
        return 2
    command, dest = argv[1], argv[2]
    try:
        if command == "classify":
            print(classify(dest).kind)
        else:
            print(s3_target(dest))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
