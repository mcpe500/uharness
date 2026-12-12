"""Trusted, offline official BigCodeBench evaluator execution."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .storage.artifacts import SessionArtifacts
from .storage.database import Database
from .util import canonical_bytes, sha256_bytes, sha256_file, utc_now


class EvaluationError(RuntimeError):
    pass


def resolved_image_digest(image: str) -> str:
    """Resolve a pulled official image to an immutable repository digest."""
    result = subprocess.run(
        ["docker", "image", "inspect", image, "--format", "{{json .RepoDigests}}"],
        check=True,
        capture_output=True,
        text=True,
    )
    references = json.loads(result.stdout)
    repository = image.split(":", 1)[0].split("@", 1)[0]
    matching = [reference for reference in references if reference.startswith(f"{repository}@sha256:")]
    if not matching:
        raise EvaluationError(f"official evaluator image has no repository digest: {image}")
    return matching[0]


def _find_result(work: Path) -> tuple[Path, Path]:
    results = list(work.glob("*_eval_results.json"))
    pass_rates = list(work.glob("*_pass_at_k.json"))
    if len(results) != 1 or len(pass_rates) != 1:
        raise EvaluationError("official evaluator did not produce exactly one result and pass-rate file")
    return results[0], pass_rates[0]


def evaluate_solution(
    database: Database,
    artifact_root: Path,
    runtime_root: Path,
    experiment_id: str,
    session_id: str,
    task_id: str,
    subset: str,
    private_records: Path,
    solution: bytes,
    evaluator_image: str,
    *,
    parallel: int = 1,
    calibrated: bool = True,
    min_time_limit: int = 1,
    max_as_limit_mb: int = 5120,
    max_data_limit_mb: int = 5120,
    max_stack_limit_mb: int = 10,
) -> dict[str, Any]:
    """Run only after Codex exits; hidden tests never enter the agent mount namespace."""
    session = database.session(session_id)
    if session["state"] not in {"completed", "evaluation_error"}:
        raise EvaluationError(f"session {session_id} is not eligible for isolated evaluation")
    revision = session["revision"] + 1
    artifacts = SessionArtifacts(artifact_root, experiment_id, session_id, revision)
    work = runtime_root / "evaluations" / session_id / str(revision)
    if work.exists():
        # Runtime staging is not research data; a leftover directory belongs to an
        # interrupted earlier attempt at this same revision and is safe to replace.
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=False)
    original_hash = sha256_bytes(solution)
    artifacts.write_bytes("original-solution.py", solution, "text/x-python")
    sample = {"task_id": task_id, "solution": solution.decode("utf-8"), "raw_solution": solution.decode("utf-8")}
    (work / "samples.jsonl").write_bytes(canonical_bytes(sample) + b"\n")
    image_reference = resolved_image_digest(evaluator_image)
    command = [
        "docker", "run", "--rm", "--network", "none", "--read-only",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "256",
        "--memory", "3g", "--cpus", "1.5", "--tmpfs", "/tmp:rw,nosuid,size=512m",
        "--volume", f"{work.resolve()}:/app/work:rw",
        "--volume", f"{private_records.resolve()}:/app/dataset/private-records.jsonl:ro",
        "--env", "BIGCODEBENCH_OVERRIDE_PATH=/app/dataset/private-records.jsonl",
        "--env", "HF_HUB_OFFLINE=1", "--env", "DATASETS_OFFLINE=1",
        "--env", "XDG_CACHE_HOME=/app/work/cache", "--workdir", "/app/work",
        image_reference,
        "--execution", "local", "--split", "instruct", "--subset", subset,
        "--samples", "/app/work/samples.jsonl", "--selective_evaluate", task_id,
        # Fire parses a bare 1 as an integer, which BigCodeBench 0.2.5 cannot iterate.
        "--pass_k", '"1"', "--parallel", str(parallel),
        "--min_time_limit", str(min_time_limit), "--max_as_limit", str(max_as_limit_mb),
        "--max_data_limit", str(max_data_limit_mb), "--max_stack_limit", str(max_stack_limit_mb),
        "--resume=false",
    ]
    if calibrated:
        command.append("--calibrated")
    started = time.monotonic()
    process = subprocess.run(command, capture_output=True, timeout=24 * 60 * 60)
    duration_ms = int((time.monotonic() - started) * 1000)
    artifacts.write_bytes("evaluator-stdout.log", process.stdout, "text/plain")
    artifacts.write_bytes("evaluator-stderr.log", process.stderr, "text/plain")
    infrastructure_error = None
    raw_result: dict[str, Any] = {}
    pass_at_k: dict[str, Any] = {}
    outcome = "not_evaluated"
    try:
        if process.returncode != 0:
            raise EvaluationError(f"official evaluator exited with status {process.returncode}")
        result_path, pass_path = _find_result(work)
        raw_result = json.loads(result_path.read_text(encoding="utf-8"))
        pass_at_k = json.loads(pass_path.read_text(encoding="utf-8"))
        artifacts.write_bytes("raw-eval-results.json", result_path.read_bytes(), "application/json")
        artifacts.write_bytes("pass-at-k.json", pass_path.read_bytes(), "application/json")
        task_results = raw_result.get("eval", {}).get(task_id, [])
        if len(task_results) != 1:
            raise EvaluationError(f"expected one evaluator result for {task_id}")
        evaluated_solution = task_results[0].get("solution")
        if isinstance(evaluated_solution, str):
            artifacts.write_text("evaluated-solution.py", evaluated_solution)
        if task_id in pass_at_k.get("failed_tasks", []):
            raise EvaluationError("ground-truth validation failed for this task")
        if pass_at_k.get("gt_pass_rate") != 1:
            raise EvaluationError(f"ground-truth pass rate is not 1: {pass_at_k.get('gt_pass_rate')!r}")
        outcome = "pass" if task_results[0].get("status") == "pass" else "fail"
    except Exception as error:
        infrastructure_error = str(error)

    evaluation = {
        "schema_version": "uharness.evaluation.v1",
        "session_id": session_id,
        "task_id": task_id,
        "evaluator": "official BigCodeBench local evaluator",
        "evaluator_source_revision": "09dd993f46c3fbf3a799465bb96d524edcb0b199",
        "evaluator_image": image_reference,
        "solution_sha256": original_hash,
        "outcome": outcome,
        "infrastructure_error": infrastructure_error,
        "calibrated": calibrated,
        "duration_ms": duration_ms,
        "process_returncode": process.returncode,
        "pass_at_k": pass_at_k or None,
        "command": command[:-1] if calibrated else command,
        "created_at": utc_now(),
    }
    artifacts.write_json("evaluation.json", evaluation)
    artifacts.finalize({"session_id": session_id, "revision": revision, "evaluation_outcome": outcome, "infrastructure_error": infrastructure_error})
    database.record_evaluation(
        session_id,
        revision,
        "09dd993f46c3fbf3a799465bb96d524edcb0b199",
        original_hash,
        outcome,
        evaluation,
        "raw-eval-results.json",
        image_digest=image_reference,
        infrastructure_error=infrastructure_error,
    )
    if infrastructure_error:
        raise EvaluationError(infrastructure_error)
    return evaluation
