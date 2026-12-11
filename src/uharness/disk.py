"""Fail-closed disk space checks; research data is never automatically pruned."""

from __future__ import annotations

import shutil
from pathlib import Path


class InsufficientDiskSpace(RuntimeError):
    pass


def ensure_free_disk(path: Path, minimum_gib: float, additional_bytes: int = 0) -> int:
    path.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(path).free
    required = int(minimum_gib * (1024**3)) + additional_bytes
    if free < required:
        raise InsufficientDiskSpace(
            f"insufficient free disk at {path}: {free} bytes available, {required} required"
        )
    return free
