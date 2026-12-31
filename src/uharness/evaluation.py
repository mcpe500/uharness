"""Trusted, offline official BigCodeBench evaluator execution."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from .storage.artifacts import SessionArtifacts
from .storage.database import Database
from .util import canonical_bytes, sha256_bytes, sha256_file, utc_now

EVALUATOR = "bigcodebench/bigcodebench-evaluate@sha256:a3cd34ec3840a49d6b7afb240f4bdd47c350bc5991043fd0a91773830f7cd405"
EVALUATOR_SETTINGS = {
    "package_version": "0.2.5", "source_revision": "09dd993f46c3fbf3a799465bb96d524edcb0b199",
    "execution": "local", "calibrated": True, "pass_k": "1", "parallel": 1,
    "min_time_limit": 1, "max_as_limit_mb": 30720, "max_data_limit_mb": 30720, "max_stack_limit_mb": 10,
}


EGRESS_NETWORK = "uharness-qwen-evaluator-internal"
EGRESS_PROXY = "http://evaluator-egress:3128"
EGRESS_CONTAINER = "uharness-qwen-evaluator-egress-1"
EGRESS_IMAGE = "mitmproxy/mitmproxy:12.3.2@sha256:1287b9c8624fb66542863408db36775f990404ad3963df85557ad430057e7687"
EGRESS_CONFIG = Path(__file__).resolve().parents[2] / "configs" / "evaluator-egress"

# Patterns in a candidate solution that could reach the reference answers or the
# evaluator's private files. A match does not change the score; it is recorded for review.
SUSPICIOUS_PATTERNS = {
    "benchmark_name": r"bigcodebench",
    "huggingface": r"huggingface|hf_hub|hf\.co\b",
    "datasets_library": r"^\s*(from|import)\s+datasets\b",
    "reference_fields": r"canonical_solution|instruct_prompt|complete_prompt|code_prompt",
    "private_records": r"private-records|BIGCODEBENCH_OVERRIDE_PATH|/app/dataset",
    "evaluator_files": r"/app/work|_eval_results|pass_at_k|egress-ca",
}
URL_PATTERN = r"https?://[^\s'\"<>)\]]+"


class EvaluationError(RuntimeError):
    pass


def allowed_urls() -> set[str]:
    text = (EGRESS_CONFIG / "allowed-urls.txt").read_text(encoding="utf-8")
    return {line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")}


def scan_solution(solution: bytes) -> dict[str, Any]:
    """Always produce a record, also when nothing matches."""
    text = solution.decode("utf-8", errors="replace")
    matches = []
    for number, line in enumerate(text.splitlines(), 1):
        for rule, pattern in SUSPICIOUS_PATTERNS.items():
            if re.search(pattern, line, re.IGNORECASE):
                matches.append({"rule": rule, "line": number, "text": line.strip()[:200]})
    urls = sorted(set(re.findall(URL_PATTERN, text)))
    unlisted = [url for url in urls if url not in allowed_urls()]
    return {
        "schema_version": "uharness.suspicion-scan.v1", "rules": sorted(SUSPICIOUS_PATTERNS),
        "matches": matches, "urls": urls, "unlisted_urls": unlisted,
        "suspicious": bool(matches or unlisted),
    }


def _egress_files(egress: Path) -> tuple[Path, Path]:
    log, ca = egress / "logs" / "egress.jsonl", egress / "ca" / "mitmproxy-ca-cert.pem"
    if not log.is_file() or not ca.is_file():
        raise EvaluationError("evaluator egress proxy log or CA certificate missing; start the evaluator-egress service")
    return log, ca


def _egress_offset(egress: Path) -> int:
    return _egress_files(egress)[0].stat().st_size


def _egress_events(egress: Path, offset: int) -> list[dict[str, Any]]:
    data = _egress_files(egress)[0].read_bytes()[offset:]
    return [json.loads(line) for line in data.splitlines() if line.strip()]


def egress_summary(events: list[dict[str, Any]]) -> dict[str, Any]:
    requests = [e for e in events if e.get("event") == "request"]
    return {
        "requests": len(requests),
        "allowed_urls": sorted({e["url"] for e in requests if e.get("allowed")}),
        "blocked_urls": sorted({e["url"] for e in requests if not e.get("allowed")}),
        "tls_failures": sum(1 for e in events if e.get("event") == "tls_failed_client"),
    }


def resolved_image_digest(image: str) -> str:
    """Resolve a pulled official image to an immutable repository digest."""
    result = subprocess.run(
        ["docker", "image", "inspect", image, "--format", "{{json .RepoDigests}}"],
        check=True,
        capture_output=True,
        text=True,
    )
    references = json.loads(result.stdout)
    if image != EVALUATOR or image not in (references or []):
        raise EvaluationError("the pinned official evaluator digest is required")
    return image


def _find_result(work: Path) -> tuple[Path, Path]:
    results = list(work.glob("*_eval_results.json"))
    pass_rates = list(work.glob("*_pass_at_k.json"))
    if len(results) != 1 or len(pass_rates) != 1:
        raise EvaluationError("official evaluator did not produce exactly one result and pass-rate file")
    return results[0], pass_rates[0]


def _execute(work: Path, private_records: Path, task_id: str, subset: str, solution: bytes,
             image_reference: str, egress: Path) -> tuple[list[str], subprocess.CompletedProcess[bytes]]:
    """The evaluator reaches the internet only through the allowlist proxy."""
    _, ca = _egress_files(egress)
    sample = {"task_id": task_id, "solution": solution.decode("utf-8"), "raw_solution": solution.decode("utf-8")}
    (work / "samples.jsonl").write_bytes(canonical_bytes(sample) + b"\n")
    command = [
        "docker", "run", "--pull=never", "--rm", "--network", EGRESS_NETWORK, "--read-only",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "256",
        "--memory", "3g", "--cpus", "1.5", "--tmpfs", "/tmp:rw,nosuid,size=512m",
        # Some tasks call nltk.download(); NLTK 3.8 stores corpora under the evaluator user's home.
        "--tmpfs", "/home/bigcodebenchuser/nltk_data:rw,nosuid,size=256m,mode=1777",
        "--volume", f"{work.resolve()}:/app/work:rw",
        "--volume", f"{private_records.resolve()}:/app/dataset/private-records.jsonl:ro",
        "--env", "BIGCODEBENCH_OVERRIDE_PATH=/app/dataset/private-records.jsonl",
        "--env", "HF_HUB_OFFLINE=1", "--env", "DATASETS_OFFLINE=1",
        "--env", "XDG_CACHE_HOME=/app/work/cache", "--workdir", "/app/work",
        "--volume", f"{ca.resolve()}:/app/egress-ca.pem:ro",
        "--env", f"HTTP_PROXY={EGRESS_PROXY}", "--env", f"HTTPS_PROXY={EGRESS_PROXY}",
        "--env", f"http_proxy={EGRESS_PROXY}", "--env", f"https_proxy={EGRESS_PROXY}",
        "--env", "NO_PROXY=", "--env", "no_proxy=",
        "--env", "REQUESTS_CA_BUNDLE=/app/egress-ca.pem", "--env", "SSL_CERT_FILE=/app/egress-ca.pem",
        "--env", "CURL_CA_BUNDLE=/app/egress-ca.pem",
        image_reference,
        "--execution", "local", "--split", "instruct", "--subset", subset,
        "--samples", "/app/work/samples.jsonl", "--selective_evaluate", task_id,
        # Fire parses a bare 1 as an integer, which BigCodeBench 0.2.5 cannot iterate.
        "--pass_k", '"1"', "--parallel", "1",
    ]
    for key in ("min_time_limit", "max_as_limit_mb", "max_data_limit_mb", "max_stack_limit_mb"):
        command.extend(["--" + key.removesuffix("_mb"), str(EVALUATOR_SETTINGS[key])])
    command.extend(["--resume=false", "--calibrated"])
    return command, subprocess.run(command, capture_output=True, timeout=24 * 60 * 60)


def _reference_failed(rates: dict[str, Any], task_id: str) -> bool:
    return task_id in rates.get("failed_tasks", []) or rates.get("gt_pass_rate") != 1


def _result(raw: dict[str, Any], rates: dict[str, Any], task_id: str,
            allow_reference_failure: bool = False) -> dict[str, Any]:
    # The official evaluator scores a sample even when its reference fails, and only warns.
    # U-Harness does the same only for tasks the protocol lists as known reference failures.
    if _reference_failed(rates, task_id) and not allow_reference_failure:
        raise EvaluationError("ground-truth validation failed for this task")
    results = raw.get("eval", {}).get(task_id, [])
    if len(results) != 1 or results[0].get("status") not in {"pass", "fail", "timeout"}:
        raise EvaluationError("missing or ambiguous official result")
    return results[0]


def _keep_reference_log(logs: Path, task_id: str, command: list[str],
                        process: subprocess.CompletedProcess[bytes], work: Path,
                        outcome: str, reason: str | None, egress_events: list[dict[str, Any]]) -> None:
    """Keep evaluator output for every reference in the trusted area, never in exports."""
    target = logs / task_id.replace("/", "_")
    target.mkdir(parents=True, exist_ok=True)
    (target / "evaluator-stdout.log").write_bytes(process.stdout or b"")
    (target / "evaluator-stderr.log").write_bytes(process.stderr or b"")
    for produced in [*work.glob("*_eval_results.json"), *work.glob("*_pass_at_k.json")]:
        shutil.copyfile(produced, target / produced.name)
    (target / "egress.jsonl").write_bytes(b"".join(canonical_bytes(e) + b"\n" for e in egress_events))
    summary = {"task_id": task_id, "outcome": outcome, "reason": reason,
               "returncode": process.returncode, "command": command,
               "egress": egress_summary(egress_events), "recorded_at": utc_now()}
    (target / "summary.json").write_bytes(canonical_bytes(summary) + b"\n")


def validate_references(root: Path, records: Path, ids: list[str], subset: str) -> dict[str, str]:
    """Use the same invocation and limits as scoring. Keep reference code out of exports.

    A failing reference never stops the pass: every selected ID is evaluated and its
    evaluator output is kept under ``root/logs`` so the cause can be read afterwards.
    """
    root.mkdir(parents=True, exist_ok=True)
    egress = root.parent / "evaluator-egress"
    _egress_files(egress)
    logs = root / "logs" / utc_now().replace(":", "-")
    tasks = {t["task_id"]: t for t in map(json.loads, records.read_bytes().splitlines())}
    outcomes = {}
    for task_id in ids:
        task = tasks[task_id]
        reference = (task["code_prompt"] + task["canonical_solution"]).encode()
        with tempfile.TemporaryDirectory(dir=root) as directory:
            work = Path(directory)
            work.chmod(0o770)
            offset = _egress_offset(egress)
            command, process = _execute(work, records, task_id, subset, reference, EVALUATOR, egress)
            events = _egress_events(egress, offset)
            reason = None
            if process.returncode:
                outcomes[task_id] = "failed"
                reason = f"reference evaluator exited with status {process.returncode}"
            else:
                try:
                    raw, rates = _find_result(work)
                    stats = json.loads(rates.read_bytes())
                    if task_id in stats.get("failed_tasks", []) or stats.get("gt_pass_rate") == 0:
                        outcomes[task_id] = "failed"
                        reason = "ground-truth validation failed"
                    else:
                        item = _result(json.loads(raw.read_bytes()), stats, task_id)
                        outcomes[task_id] = "passed" if item["status"] == "pass" else "failed"
                        if outcomes[task_id] == "failed":
                            reason = f"reference status {item['status']}"
                except EvaluationError as error:
                    outcomes[task_id] = "failed"
                    reason = str(error)
            _keep_reference_log(logs, task_id, command, process, work, outcomes[task_id], reason, events)
    return outcomes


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
    records_sha256: str,
    known_reference_failure: bool = False,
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
    # Scanned before execution and recorded for every evaluation, including clean ones.
    suspicion = scan_solution(solution)
    artifacts.write_json("suspicion-scan.json", suspicion)
    egress = runtime_root.parent / "trusted" / "evaluator-egress"
    egress_events: list[dict[str, Any]] = []
    egress_error = None
    image_reference = evaluator_image
    reference_failed = None
    command: list[str] = []
    return_code = None
    raw_ref = None
    started = time.monotonic()
    infrastructure_error = None
    raw_result: dict[str, Any] = {}
    pass_at_k: dict[str, Any] = {}
    outcome = "not_evaluated"
    try:
        if sha256_file(private_records) != records_sha256:
            raise EvaluationError("private records changed after validation")
        resolved_image_digest(image_reference)
        offset = _egress_offset(egress)
        try:
            command, process = _execute(work, private_records, task_id, subset, solution, image_reference, egress)
        finally:
            try:
                egress_events = _egress_events(egress, offset)
            except Exception as error:
                egress_error = str(error)
        if egress_error:
            raise EvaluationError(f"evaluator egress log unreadable: {egress_error}")
        return_code = process.returncode
        artifacts.write_bytes("evaluator-stdout.log", process.stdout, "text/plain")
        artifacts.write_bytes("evaluator-stderr.log", process.stderr, "text/plain")
        if process.returncode != 0:
            raise EvaluationError(f"official evaluator exited with status {process.returncode}")
        result_path, pass_path = _find_result(work)
        raw_result = json.loads(result_path.read_text(encoding="utf-8"))
        pass_at_k = json.loads(pass_path.read_text(encoding="utf-8"))
        artifacts.write_bytes("raw-eval-results.json", result_path.read_bytes(), "application/json")
        artifacts.write_bytes("pass-at-k.json", pass_path.read_bytes(), "application/json")
        raw_ref = "raw-eval-results.json"
        reference_failed = _reference_failed(pass_at_k, task_id)
        item = _result(raw_result, pass_at_k, task_id, known_reference_failure)
        evaluated_solution = item.get("solution")
        if isinstance(evaluated_solution, str):
            artifacts.write_text("evaluated-solution.py", evaluated_solution)
        outcome = "pass" if item["status"] == "pass" else "fail"
    except Exception as error:
        infrastructure_error = str(error)

    artifacts.write_bytes("evaluator-egress.jsonl",
                          b"".join(canonical_bytes(e) + b"\n" for e in egress_events), "application/x-ndjson")
    egress_record = egress_summary(egress_events)
    suspicion = {**suspicion, "egress": egress_record,
                 "suspicious": suspicion["suspicious"] or bool(egress_record["blocked_urls"])}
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
        "calibrated": True,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "process_returncode": return_code,
        "pass_at_k": pass_at_k or None,
        "command": command,
        "evaluator_network": EGRESS_NETWORK,
        "known_reference_failure": known_reference_failure,
        "reference_failed": reference_failed,
        "suspicion": suspicion,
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
        raw_ref,
        image_digest=image_reference,
        infrastructure_error=infrastructure_error,
    )
    if infrastructure_error:
        raise EvaluationError(infrastructure_error)
    return evaluation
