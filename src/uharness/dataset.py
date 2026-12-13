"""Pinned BigCodeBench preparation with strict public/private task separation."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx

from .util import atomic_json, atomic_write, canonical_bytes, sha256_bytes, sha256_file, utc_now

DATASET_FILES = "data/{split}-00000-of-00001.parquet"
PRIVATE_FIELDS = {
    "task_id", "complete_prompt", "instruct_prompt", "canonical_solution", "code_prompt",
    "test", "entry_point", "doc_struct", "libs",
}


class DatasetError(RuntimeError):
    pass


def _download(url: str, destination: Path, maximum_bytes: int = 128 * 1024 * 1024) -> str:
    import hashlib
    digest = hashlib.sha256()
    size = 0
    with httpx.stream("GET", url, follow_redirects=True, timeout=120.0) as response:
        response.raise_for_status()
        with destination.open("xb") as handle:
            for chunk in response.iter_bytes(1024 * 1024):
                size += len(chunk)
                if size > maximum_bytes:
                    raise DatasetError("dataset exceeds the configured download bound")
                digest.update(chunk)
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
    return digest.hexdigest()


def _records(parquet: Path) -> list[dict[str, Any]]:
    try:
        import pyarrow.parquet as pq
    except ImportError as error:
        raise DatasetError("dataset preparation requires the 'benchmark' extra (pyarrow)") from error
    table = pq.read_table(parquet)
    rows = table.to_pylist()
    for row in rows:
        missing = PRIVATE_FIELDS - set(row)
        if missing:
            raise DatasetError(f"dataset task lacks required fields: {sorted(missing)}")
    return rows


def prepare_dataset(
    trusted_root: Path,
    *,
    repository: str = "bigcode/bigcodebench-hard",
    revision: str = "298d2cc7b96612e15e47313c3603ee124cee0c1f",
    split: str = "v0.1.4",
    subset: str = "hard",
    expected_sha256: str | None = None,
    offline: bool = False,
) -> dict[str, Any]:
    """Download once, hash immutably, and validate task identity/count.

    The private records contain tests and reference solutions. They remain under the
    trusted root and are never mounted into an agent container.
    """
    if subset not in {"hard", "full"}:
        raise DatasetError("subset must be 'hard' or 'full'")
    if len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision):
        raise DatasetError("dataset revision must be a full lowercase Git commit SHA")
    if repository not in {"bigcode/bigcodebench-hard", "bigcode/bigcodebench"}:
        raise DatasetError("only official BigCodeBench Hugging Face repositories are allowed")
    expected_repository = "bigcode/bigcodebench-hard" if subset == "hard" else "bigcode/bigcodebench"
    if repository != expected_repository:
        raise DatasetError(f"subset {subset} requires repository {expected_repository}")
    relative = DATASET_FILES.format(split=split)
    url = f"https://huggingface.co/datasets/{repository}/resolve/{revision}/{relative}"
    destination = trusted_root / "datasets" / repository.replace("/", "__") / revision / split
    destination.mkdir(parents=True, exist_ok=True)
    raw = destination / "source.parquet"
    if raw.exists():
        actual_sha = sha256_file(raw)
    elif offline:
        raise DatasetError("pinned dataset is not cached; prepare it separately")
    else:
        actual_sha = _download(url, raw)
    if expected_sha256 is not None and actual_sha != expected_sha256:
        raise DatasetError(f"dataset SHA-256 mismatch: expected {expected_sha256}, got {actual_sha}")

    normalized = destination / "private-records.jsonl"
    normalized_sha = sha256_file(normalized) if normalized.exists() else None
    if normalized.exists():
        rows = [json.loads(line) for line in normalized.read_text(encoding="utf-8").splitlines() if line]
    else:
        rows = _records(raw)
        payload = b"".join(canonical_bytes(row) + b"\n" for row in rows)
        atomic_write(normalized, payload)
        normalized_sha = sha256_bytes(payload)
    identifiers = [row["task_id"] for row in rows]
    expected_count = 148 if subset == "hard" else 1140
    if len(rows) != expected_count or len(set(identifiers)) != expected_count:
        raise DatasetError(
            f"{subset} dataset must contain {expected_count} unique tasks; got {len(rows)} rows and {len(set(identifiers))} IDs"
        )
    if any(not isinstance(task_id, str) or not task_id.startswith("BigCodeBench/") for task_id in identifiers):
        raise DatasetError("invalid BigCodeBench task identifier")
    manifest = {
        "schema_version": "uharness.dataset.v1",
        "repository": repository,
        "revision": revision,
        "split": split,
        "subset": subset,
        "source_url": url,
        "source_parquet": {"path": raw.name, "sha256": actual_sha, "bytes": raw.stat().st_size},
        "private_records": {"path": normalized.name, "sha256": normalized_sha, "bytes": normalized.stat().st_size},
        "task_count": len(rows),
        "task_ids_sha256": sha256_bytes(canonical_bytes(sorted(identifiers))),
        "prepared_at": utc_now(),
    }
    manifest_path = destination / "manifest.json"
    if manifest_path.exists():
        existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        for key in ("repository", "revision", "split", "subset", "source_parquet", "private_records", "task_count", "task_ids_sha256"):
            if existing[key] != manifest[key]:
                raise DatasetError(f"existing dataset manifest differs at {key}")
        return existing
    atomic_json(manifest_path, manifest)
    return manifest


def load_private_records(manifest_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    root = manifest_path.parent
    private = manifest["private_records"]
    path = root / private["path"]
    if sha256_file(path) != private["sha256"] or path.stat().st_size != private["bytes"]:
        raise DatasetError("private dataset records failed integrity verification")
    source = manifest["source_parquet"]
    source_path = root / source["path"]
    if sha256_file(source_path) != source["sha256"]:
        raise DatasetError("source parquet failed integrity verification")
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    if len(rows) != manifest["task_count"]:
        raise DatasetError("private dataset count differs from its manifest")
    return manifest, rows


def agent_prompt(task: dict[str, Any]) -> str:
    """Construct the only benchmark input exposed to Codex Instruct sessions."""
    return (
        f"BigCodeBench task: {task['task_id']}\n\n"
        f"{task['instruct_prompt']}\n\n"
        f"Write the complete self-contained Python solution to /workspace/solution.py. "
        f"The required entry point is `{task['entry_point']}`. Include necessary imports. "
        "Do not search for reference solutions or hidden tests. You may run only checks you create yourself. "
        "The session ends before the official isolated evaluator runs.\n"
    )


def public_task(task: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": task["task_id"],
        "benchmark": "bigcodebench",
        "subset": "hard" if "hard" in str(task.get("_dataset_repository", "")) else "full",
        "split": "instruct",
        "prompt_sha256": sha256_bytes(agent_prompt(task).encode("utf-8")),
        "metadata": {"entry_point": task["entry_point"], "libs": task.get("libs")},
    }
