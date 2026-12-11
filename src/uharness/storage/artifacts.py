"""Immutable per-session artifact revisions and deterministic JSONL compression."""

from __future__ import annotations

import gzip
import json
import os
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from ..util import atomic_json, atomic_write, canonical_bytes, require_safe_component, sha256_file, utc_now

MEDIA_TYPES = {
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".gz": "application/gzip",
    ".py": "text/x-python",
    ".txt": "text/plain",
    ".log": "text/plain",
    ".toml": "application/toml",
}


def safe_relative_path(path: str) -> PurePosixPath:
    candidate = PurePosixPath(path)
    if candidate.is_absolute() or not candidate.parts or any(part in {"", ".", ".."} for part in candidate.parts):
        raise ValueError(f"unsafe artifact path: {path!r}")
    return candidate


class SessionArtifacts:
    """One trusted revision; active journals remain durable after finalization."""

    def __init__(self, root: Path, experiment_id: str, session_id: str, revision: int = 0) -> None:
        self.root = root
        self.experiment_id = require_safe_component(experiment_id, "experiment_id")
        self.session_id = require_safe_component(session_id, "session_id")
        if revision < 0:
            raise ValueError("revision cannot be negative")
        self.revision = revision
        self.base = (
            root / "experiments" / self.experiment_id / "sessions" / self.session_id / str(revision)
        )
        self.base.mkdir(parents=True, exist_ok=False)
        self._channels: dict[str, BinaryIO] = {}
        self._finalized = False

    def path(self, relative: str) -> Path:
        safe = safe_relative_path(relative)
        return self.base.joinpath(*safe.parts)

    def write_bytes(self, relative: str, data: bytes, media_type: str | None = None) -> dict[str, Any]:
        if self._finalized:
            raise RuntimeError("session revision is finalized")
        path = self.path(relative)
        atomic_write(path, data, mode=0o640)
        return self.reference(relative, media_type)

    def write_json(self, relative: str, value: Any) -> dict[str, Any]:
        return self.write_bytes(relative, canonical_bytes(value) + b"\n", "application/json")

    def write_text(self, relative: str, value: str) -> dict[str, Any]:
        return self.write_bytes(relative, value.encode("utf-8"), "text/plain")

    def append(self, channel: str, value: Any) -> None:
        """Append, flush, and fsync before any provider response is forwarded."""
        if self._finalized:
            raise RuntimeError("session revision is finalized")
        require_safe_component(channel, "telemetry channel")
        handle = self._channels.get(channel)
        if handle is None:
            path = self.path(f"{channel}.jsonl")
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = path.open("ab", buffering=0)
            self._channels[channel] = handle
        handle.write(canonical_bytes(value) + b"\n")
        os.fsync(handle.fileno())

    def append_text(self, relative: str, value: str) -> None:
        if self._finalized:
            raise RuntimeError("session revision is finalized")
        path = self.path(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())

    def reference(self, relative: str, media_type: str | None = None) -> dict[str, Any]:
        path = self.path(relative)
        suffix = path.suffix
        return {
            "path": relative,
            "bytes": path.stat().st_size,
            "sha256": sha256_file(path),
            "media_type": media_type or MEDIA_TYPES.get(suffix, "application/octet-stream"),
        }

    def finalize(self, summary: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._finalized:
            raise RuntimeError("session revision is already finalized")
        for handle in self._channels.values():
            handle.close()
        self._channels.clear()
        for active in sorted(self.base.glob("*.jsonl")):
            compressed = active.with_suffix(".jsonl.gz")
            with active.open("rb") as source, compressed.open("xb") as raw:
                with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as target:
                    while chunk := source.read(1024 * 1024):
                        target.write(chunk)
                raw.flush()
                os.fsync(raw.fileno())
        if summary is not None:
            self.write_json("summary.json", summary)
        self._finalized = True
        files = []
        for path in sorted(self.base.rglob("*")):
            if not path.is_file() or path.name == "manifest.json":
                continue
            relative = path.relative_to(self.base).as_posix()
            if path.parent == self.base and path.suffix == ".jsonl":
                continue  # Active uncompressed journals are retained but not published.
            files.append(self.reference(relative))
        manifest = {
            "schema_version": "uharness.session.v1",
            "experiment_id": self.experiment_id,
            "session_id": self.session_id,
            "revision": self.revision,
            "created_at": utc_now(),
            "files": files,
        }
        atomic_json(self.base / "manifest.json", manifest)
        return manifest


def published_revision_files(base: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Resolve only files listed by a finalized immutable session manifest."""
    manifest_path = base / "manifest.json"
    with manifest_path.open("r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    result = []
    for entry in manifest["files"]:
        relative = safe_relative_path(entry["path"])
        path = base.joinpath(*relative.parts)
        if not path.is_file() or path.is_symlink():
            raise FileNotFoundError(f"published artifact missing or unsafe: {path}")
        if path.stat().st_size != entry["bytes"] or sha256_file(path) != entry["sha256"]:
            raise RuntimeError(f"published artifact failed integrity verification: {path}")
        result.append((path, entry))
    return result
