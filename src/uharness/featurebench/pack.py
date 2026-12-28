"""Pack a finished session into one verified tar.zst so a long campaign fits on the disk.

A FeatureBench session leaves about 200 MB of artifacts (every request body, the event
journal, the raw stream) plus the official harness's working directory. Packing keeps
every byte: the archive is read back and every file is compared, by size and SHA-256,
with the list taken before packing, and the originals are removed only when the two
match exactly. `unpack` puts a session back where it was, checked the same way.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import Any

from ..util import atomic_json, require_safe_component, utc_now

ZSTD_LEVEL = 10


def _listing(data_dir: Path, sources: list[Path]) -> dict[str, dict[str, Any]]:
    files: dict[str, dict[str, Any]] = {}
    for source in sources:
        for directory, names, filenames in os.walk(source):
            names.sort()
            for name in sorted(filenames) + [n for n in names if (Path(directory) / n).is_symlink()]:
                path = Path(directory) / name
                relative = path.relative_to(data_dir).as_posix()
                if path.is_symlink():
                    files[relative] = {"type": "symlink", "target": os.readlink(path)}
                elif path.is_file():
                    digest = hashlib.sha256()
                    with path.open("rb") as handle:
                        while chunk := handle.read(1024 * 1024):
                            digest.update(chunk)
                    files[relative] = {"type": "file", "bytes": path.stat().st_size, "sha256": digest.hexdigest()}
                else:
                    raise RuntimeError(f"cannot pack special file: {path}")
    return files


def _archive_listing(archive: Path) -> dict[str, dict[str, Any]]:
    process = subprocess.Popen(["zstd", "-dcq", str(archive)], stdout=subprocess.PIPE)
    files: dict[str, dict[str, Any]] = {}
    try:
        with tarfile.open(fileobj=process.stdout, mode="r|") as tar:
            for member in tar:
                if member.isdir():
                    continue
                if member.issym():
                    files[member.name] = {"type": "symlink", "target": member.linkname}
                elif member.isfile():
                    digest = hashlib.sha256()
                    handle = tar.extractfile(member)
                    size = 0
                    while chunk := handle.read(1024 * 1024):
                        digest.update(chunk)
                        size += len(chunk)
                    files[member.name] = {"type": "file", "bytes": size, "sha256": digest.hexdigest()}
                else:
                    raise RuntimeError(f"unexpected archive member: {member.name}")
    finally:
        if process.stdout is not None:
            process.stdout.close()
        code = process.wait()
    if code != 0:
        raise RuntimeError(f"zstd could not read {archive} (exit {code})")
    return files


def pack_session(data_dir: Path, experiment_id: str, session_id: str, runtime: Path) -> dict[str, Any] | None:
    """Pack one session; returns the record, or None when there is nothing left to pack."""
    require_safe_component(experiment_id, "experiment_id")
    require_safe_component(session_id, "session_id")
    session_dir = data_dir / "artifacts" / "experiments" / experiment_id / "sessions" / session_id
    work_dir = runtime / "sessions" / session_id
    sources = [path for path in (session_dir, work_dir) if path.exists()]
    if not sources:
        return None
    packed = data_dir / "artifacts" / "experiments" / experiment_id / "packed"
    packed.mkdir(parents=True, exist_ok=True)
    archive = packed / f"{session_id}.tar.zst"
    record_path = packed / f"{session_id}.json"
    if record_path.exists():
        # Already packed: whatever is left could not be removed, and packing it again
        # would replace the full archive with a partial one.
        raise FileExistsError(f"{session_id} is already packed; remove what is left by hand")
    partial = packed / f".{session_id}.tar.zst.partial"
    partial.unlink(missing_ok=True)
    before = _listing(data_dir, sources)
    members = [path.relative_to(data_dir).as_posix() for path in sources]
    with partial.open("wb") as out:
        tar = subprocess.Popen(["tar", "-C", str(data_dir), "--sort=name", "-cf", "-", *members],
                               stdout=subprocess.PIPE)
        zstd = subprocess.run(["zstd", f"-{ZSTD_LEVEL}", "-T0", "-q", "-c"], stdin=tar.stdout, stdout=out)
        tar.stdout.close()
        if tar.wait() != 0 or zstd.returncode != 0:
            raise RuntimeError(f"packing {session_id} failed (tar {tar.returncode}, zstd {zstd.returncode})")
        out.flush()
        os.fsync(out.fileno())
    after = _archive_listing(partial)
    if after != before:
        missing = sorted(set(before) - set(after))
        changed = sorted(k for k in set(before) & set(after) if before[k] != after[k])
        partial.unlink()
        raise RuntimeError(f"archive of {session_id} does not match: missing {missing[:5]}, changed {changed[:5]}")
    os.replace(partial, archive)
    record = {"session_id": session_id, "experiment_id": experiment_id, "packed_at": utc_now(),
              "archive": archive.name, "archive_bytes": archive.stat().st_size,
              "original_bytes": sum(v.get("bytes", 0) for v in before.values()),
              "sources": members, "verified": True, "files": before}
    atomic_json(record_path, record, overwrite=True)
    for source in sources:
        shutil.rmtree(source)
    return {k: v for k, v in record.items() if k != "files"}


def unpack_session(data_dir: Path, experiment_id: str, session_id: str) -> dict[str, Any]:
    """Restore a packed session in place, refusing to overwrite, then check every file."""
    packed = data_dir / "artifacts" / "experiments" / experiment_id / "packed"
    record = json.loads((packed / f"{session_id}.json").read_text(encoding="utf-8"))
    for source in record["sources"]:
        if (data_dir / source).exists():
            raise FileExistsError(f"refusing to overwrite {data_dir / source}")
    process = subprocess.Popen(["zstd", "-dcq", str(packed / record["archive"])], stdout=subprocess.PIPE)
    extract = subprocess.run(["tar", "-C", str(data_dir), "-xf", "-"], stdin=process.stdout)
    process.stdout.close()
    if process.wait() != 0 or extract.returncode != 0:
        raise RuntimeError(f"unpacking {session_id} failed")
    restored = _listing(data_dir, [data_dir / source for source in record["sources"]])
    if restored != record["files"]:
        raise RuntimeError(f"restored files of {session_id} do not match the record")
    return {"session_id": session_id, "files": len(restored)}
