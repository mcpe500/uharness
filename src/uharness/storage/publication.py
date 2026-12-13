"""Consistent research snapshots, immutable blobs, and atomic manifests."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import CONTRACT_VERSION
from ..disk import ensure_free_disk
from ..util import (
    atomic_json,
    atomic_write,
    canonical_bytes,
    new_id,
    require_safe_component,
    sha256_bytes,
    sha256_file,
    utc_now,
)
from .artifacts import published_revision_files
from .database import Database

SHA256_HEX = set("0123456789abcdef")


def _scope_copy(snapshot: Path, experiment: str) -> None:
    """Restrict a disposable SQLite backup, never the writer or an existing export."""
    connection = sqlite3.connect(snapshot)
    try:
        connection.execute("PRAGMA secure_delete=ON")
        connection.execute("CREATE TEMP TABLE keep AS SELECT id FROM run_slots WHERE experiment_id=?", (experiment,))
        connection.execute("CREATE TEMP TABLE kept AS SELECT id FROM sessions WHERE slot_id IN keep")
        connection.execute("CREATE TEMP TABLE calls AS SELECT id FROM requests WHERE session_id IN kept")
        for table in ("model_calls", "request_actions"):
            connection.execute(f"DELETE FROM {table} WHERE request_id NOT IN calls")
        for table in ("events", "telemetry_gaps", "artifacts", "evaluations", "resources", "tool_actions", "requests"):
            connection.execute(f"DELETE FROM {table} WHERE session_id IS NULL OR session_id NOT IN kept")
        connection.execute("DELETE FROM sessions WHERE id NOT IN kept")
        connection.execute("DELETE FROM run_slots WHERE id NOT IN keep")
        connection.execute("DELETE FROM experiments WHERE id!=?", (experiment,))
        connection.execute("DELETE FROM tasks WHERE id NOT IN (SELECT task_id FROM run_slots)")
        connection.execute("DELETE FROM configurations WHERE hash NOT IN (SELECT configuration_hash FROM experiments)")
        connection.execute("DELETE FROM devices WHERE id NOT IN (SELECT device_id FROM sessions WHERE device_id IS NOT NULL)")
        connection.execute("DELETE FROM exports")
        if connection.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("campaign snapshot contains external references")
        connection.commit()
        connection.execute("VACUUM")
    finally:
        connection.close()


class BlobStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def path_for(self, digest: str) -> Path:
        if len(digest) != 64 or any(character not in SHA256_HEX for character in digest):
            raise ValueError("invalid SHA-256 blob identifier")
        return self.root / "sha256" / digest[:2] / digest

    def add_bytes(self, data: bytes) -> dict[str, Any]:
        digest = sha256_bytes(data)
        path = self.path_for(digest)
        if not path.exists():
            atomic_write(path, data, mode=0o640)
        return {"sha256": digest, "bytes": len(data)}

    def add_file(self, source: Path) -> dict[str, Any]:
        temporary_descriptor, temporary_name = tempfile.mkstemp(prefix=".blob-", dir=self.root)
        temporary = Path(temporary_name)
        import hashlib
        digest = hashlib.sha256()
        size = 0
        try:
            with os.fdopen(temporary_descriptor, "wb") as target, source.open("rb") as input_file:
                while chunk := input_file.read(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            hexadecimal = digest.hexdigest()
            destination = self.path_for(hexadecimal)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                if sha256_file(destination) != hexadecimal:
                    raise RuntimeError(f"existing blob is corrupt: {hexadecimal}")
                temporary.unlink()
            else:
                os.chmod(temporary, 0o640)
                os.link(temporary, destination)
                temporary.unlink()
            return {"sha256": hexadecimal, "bytes": size}
        finally:
            temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class PublishResult:
    manifest: dict[str, Any]
    created: bool


class Publisher:
    def __init__(self, database: Database, artifact_root: Path, export_root: Path, min_free_disk_gib: float = 5.0) -> None:
        self.database = database
        self.artifact_root = artifact_root
        self.export_root = export_root
        self.export_root.mkdir(parents=True, exist_ok=True)
        self.exports_dir = self.export_root / "exports"
        self.exports_dir.mkdir(exist_ok=True)
        self.blobs = BlobStore(self.export_root / "blobs")
        self.min_free_disk_gib = min_free_disk_gib

    @property
    def latest_path(self) -> Path:
        return self.export_root / "latest.json"

    def latest(self) -> dict[str, Any] | None:
        if not self.latest_path.exists():
            return None
        with self.latest_path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def list_exports(self, cursor: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        manifests = []
        for path in self.exports_dir.glob("*/manifest.json"):
            with path.open("r", encoding="utf-8") as handle:
                manifests.append(json.load(handle))
        manifests.sort(key=lambda item: (item["created_at"], item["export_id"]))
        if cursor is not None:
            positions = [index for index, item in enumerate(manifests) if item["export_id"] == cursor]
            if not positions:
                raise KeyError(cursor)
            manifests = manifests[positions[0] + 1 :]
        return manifests[:limit]

    def publish(
        self, include_active: bool = False, *, allow_missing_session_manifests: bool = False,
        experiment_id: str | None = None,
    ) -> PublishResult:
        if include_active:
            raise NotImplementedError("active checkpoint publication is not enabled in v0.1.0")
        ensure_free_disk(self.export_root, self.min_free_disk_gib)
        with tempfile.TemporaryDirectory(dir=self.export_root) as directory:
            path = Path(directory) / "working.sqlite"
            self.database.backup_to(path)
            if experiment_id is not None:
                _scope_copy(path, require_safe_component(experiment_id))
            frozen = Database(path, self.database.source_id)
            try:
                if experiment_id is not None and not frozen.experiment(experiment_id):
                    raise ValueError("unknown experiment")
                if frozen.query("SELECT 1 FROM sessions WHERE state='running' LIMIT 1"):
                    raise RuntimeError("cannot publish active sessions")
                return self._publish_copy(frozen, experiment_id, allow_missing_session_manifests)
            finally:
                frozen.close()

    def _publish_copy(self, frozen: Database, experiment_id: str | None,
                      allow_missing_session_manifests: bool) -> PublishResult:
        sessions = frozen.published_sessions()
        artifacts: list[dict[str, Any]] = []
        session_revisions = []
        missing_session_manifests = []
        for session in sessions:
            experiment = require_safe_component(session["experiment_id"])
            session_id = require_safe_component(session["session_id"])
            revision = session["revision"]
            base = self.artifact_root / "experiments" / experiment / "sessions" / session_id / str(revision)
            prefix = f"experiments/{experiment}/sessions/{session_id}/{revision}"
            manifest_path = base / "manifest.json"
            if not manifest_path.exists():
                if not allow_missing_session_manifests:
                    raise FileNotFoundError(
                        f"session manifest missing: {manifest_path}; review the session or explicitly "
                        "use --allow-missing-session-manifests to publish a partial snapshot"
                    )
                missing_session_manifests.append({
                    "experiment_id": experiment, "session_id": session_id, "revision": revision,
                })
                continue
            for path, entry in published_revision_files(base):
                artifacts.append({"source": path, **entry, "path": f"{prefix}/{entry['path']}"})
            session_revisions.append({"experiment_id": experiment, "session_id": session_id, "revision": revision})

        logical = {
            "database": frozen.logical_fingerprint(),
            "experiment_id": experiment_id,
            "artifacts": [
                {"path": item["path"], "sha256": item["sha256"], "bytes": item["bytes"]}
                for item in artifacts
            ],
            "session_revisions": session_revisions,
            "missing_session_manifests": missing_session_manifests,
        }
        fingerprint = sha256_bytes(canonical_bytes(logical))
        previous = self.latest()
        if previous is not None and previous["content_fingerprint"] == fingerprint:
            return PublishResult(previous, False)

        export_id = new_id("export")
        staging = self.export_root / f".staging-{export_id}"
        staging.mkdir()
        try:
            snapshot = staging / "database.sqlite"
            frozen.backup_to(snapshot)
            database_ref = self.blobs.add_file(snapshot)
            files = [
                {
                    "path": "database.sqlite",
                    "media_type": "application/vnd.sqlite3",
                    **database_ref,
                }
            ]
            for item in artifacts:
                blob = self.blobs.add_file(item["source"])
                if blob["sha256"] != item["sha256"] or blob["bytes"] != item["bytes"]:
                    raise RuntimeError(f"artifact changed during publication: {item['path']}")
                files.append({
                    "path": item["path"],
                    "media_type": item["media_type"],
                    **blob,
                })
            for entry in files:
                blob_path = self.blobs.path_for(entry["sha256"])
                if blob_path.stat().st_size != entry["bytes"] or sha256_file(blob_path) != entry["sha256"]:
                    raise RuntimeError(f"blob verification failed: {entry['sha256']}")
            manifest = {
                "contract_version": CONTRACT_VERSION,
                "schema_version": CONTRACT_VERSION,
                "source_id": self.database.source_id,
                "export_id": export_id,
                "parent_export_id": previous["export_id"] if previous else None,
                "created_at": utc_now(),
                "watermark": frozen.watermark,
                "completeness": "partial" if missing_session_manifests else "final",
                "content_fingerprint": fingerprint,
                "experiment_id": experiment_id,
                "assessment": {row["id"]: frozen.experiment_summary(row["id"])
                               for row in frozen.query("SELECT id FROM experiments")},
                "usage": frozen.usage_summary(),
                "coverage": frozen.coverage(),
                "database": files[0],
                "files": files[1:],  # The database has its own reference.
                "session_revisions": session_revisions,
                "missing_session_manifests": missing_session_manifests,
            }
            # The manifest is published last; latest.json changes only after verification.
            atomic_json(staging / "manifest.json", manifest, mode=0o640)
            destination = self.exports_dir / export_id
            os.rename(staging, destination)
            atomic_json(self.latest_path, manifest, overwrite=True, mode=0o640)
            return PublishResult(manifest, True)
        finally:
            if staging.exists():
                import shutil
                shutil.rmtree(staging)


def verify_snapshot(path: Path) -> None:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        result = connection.execute("PRAGMA quick_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError(f"SQLite quick_check failed: {result}")
    finally:
        connection.close()
