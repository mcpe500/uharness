"""Offline reference evidence, effective runtime identity and immutable launch plans."""
from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Any

from .config import REASONING_EFFORT, Settings
from .evaluation import (EGRESS_CONFIG, EGRESS_CONTAINER, EGRESS_IMAGE, EGRESS_NETWORK, EGRESS_PROXY, EVALUATOR,
                         EVALUATOR_SETTINGS, resolved_image_digest, validate_references)
from .runner import AGENT_IMAGE, CODEX_SANDBOX_MODE, RunnerEnvironment, render_config
from .util import atomic_json, canonical_bytes, require_safe_component, sha256_bytes, sha256_file, utc_now

ROOT = Path(__file__).resolve().parents[2]
NETWORK = "uharness-qwen-agent-internal"
PROTOCOL_KEYS = frozenset({
    "schema_version", "phase", "experiment_id", "benchmark", "subset", "split", "dataset_repository",
    "dataset_revision", "dataset_split", "mode", "concurrency", "provider", "provider_base_url", "model",
    "codex_version", "reasoning_effort", "reasoning_summary", "provider_request_retries", "provider_stream_retries",
    "additional_compression", "local_slm", "intelligent_routing", "web_search", "provider_timeout_seconds", "evaluator",
})
CONFIG_EXTRAS = frozenset({"replications", "launch_requires", "task_limit", "exclude_hard_task_ids", "docker_network",
                           "known_reference_failures", "wait_for_provider_quota", "continues"})
CONFIG_KEYS = PROTOCOL_KEYS | CONFIG_EXTRAS


def digest(value: Any) -> str:
    return sha256_bytes(canonical_bytes(value))


def select_tasks(args: Any, config: dict[str, Any], rows: list[dict[str, Any]],
                 manifest: dict[str, Any], settings: Settings) -> list[dict[str, Any]]:
    """Never let CLI overrides silently shrink or change the approved selection."""
    require_safe_component(args.experiment)
    expected = {
        "schema_version": "uharness.experiment.v1", "phase": args.phase, "experiment_id": args.experiment,
        "benchmark": "bigcodebench", "subset": args.subset, "split": "instruct",
        "dataset_repository": manifest["repository"], "dataset_revision": manifest["revision"],
        "dataset_split": manifest["split"], "mode": "baseline", "concurrency": 1,
        "provider": settings.provider, "provider_base_url": settings.provider_base_url,
        "model": settings.model, "codex_version": "0.175.0", "reasoning_effort": REASONING_EFFORT,
        "reasoning_summary": "none", "provider_request_retries": 0, "provider_stream_retries": 0,
        "additional_compression": False, "local_slm": False, "intelligent_routing": False,
        "web_search": "disabled", "provider_timeout_seconds": 300, "evaluator": EVALUATOR_SETTINGS,
    }
    if settings.request_timeout_seconds != 300 or settings.codex_version != "0.175.0" or settings.bigcodebench_version != "0.2.5":
        raise RuntimeError("unexpected runtime version or timeout")
    if set(expected) != PROTOCOL_KEYS:
        raise RuntimeError("protocol key list out of date")
    for key, value in expected.items():
        if canonical_bytes(config.get(key)) != canonical_bytes(value):
            raise RuntimeError(f"protocol mismatch: {key}")
    allowed = set(expected) | CONFIG_EXTRAS
    if set(config) - allowed or config.get("docker_network", NETWORK) != NETWORK:
        raise RuntimeError("unsupported configuration or network override")
    if type(config.get("wait_for_provider_quota", False)) is not bool:
        raise RuntimeError("wait_for_provider_quota must be true or false")
    gates = config.get("launch_requires", {})
    required = {"reference_solution_gate", "provider_policy_approval", "live_provider_gate",
                "explicit_hard_campaign_flag" if args.subset == "hard" else "explicit_campaign_flag"}
    if set(gates) != required or any(gates[k] is not True for k in required):
        raise RuntimeError("required launch gates cannot be disabled")
    count = config.get("replications")
    if type(count) is not int or count < 1 or args.replications not in (None, count) or args.parallel != 1:
        raise RuntimeError("replication or concurrency mismatch")
    if args.limit != config.get("task_limit") or args.exclude_hard_task_ids is not config.get("exclude_hard_task_ids", False):
        raise RuntimeError("task selection differs from the protocol")
    if args.limit is not None and not 0 < args.limit <= len(rows):
        raise RuntimeError("invalid task limit")
    if args.phase == "pilot" and (args.subset != "full" or not args.exclude_hard_task_ids or not args.limit):
        raise RuntimeError("pilot must exclude Hard IDs before selecting tasks")
    if args.phase == "pilot" and (manifest["revision"] != "b74c0d0bf70d2c0bc459be537895cca163007f1a"
                                  or manifest["split"] != Settings.dataset_split):
        raise RuntimeError("unexpected pilot dataset")
    if args.subset == "hard" and (args.limit is not None or len(rows) != 148):
        raise RuntimeError("no partial Hard protocol is configured")
    if args.phase == "main" and (args.limit is not None or args.exclude_hard_task_ids):
        raise RuntimeError("formal subset policy is not configured")
    tasks = rows[:args.limit]
    if not tasks or len({t["id"] for t in tasks}) != len(tasks):
        raise RuntimeError("empty or duplicate task selection")
    known = config.get("known_reference_failures", {})
    if (not isinstance(known, dict) or set(known) - {t["id"] for t in tasks}
            or any(not isinstance(v, str) or not v.strip() for v in known.values())):
        raise RuntimeError("known reference failures must name selected tasks with a reason")
    return tasks


# Settings that may differ between an interrupted experiment and its continuation.
CONTINUATION_CHANGES = {"experiment_id", "provider_base_url", "continues"}


def continuation_tasks(config: dict[str, Any], tasks: list[dict[str, Any]], database: Any) -> list[dict[str, Any]]:
    """Tasks a continuation still has to run; all tasks when the experiment continues nothing.

    An experiment cut off by a provider endpoint change is continued in a new experiment,
    because the endpoint is part of the frozen plan. The continuation names the earlier
    experiment and the tasks it completed in every replication; both are checked against the
    database, so the two experiments together hold each selected task exactly once. Everything
    except the endpoint must equal the earlier protocol. The earlier slots and sessions stay
    untouched: tasks it left unfinished are run again here, and its attempts remain recorded.
    """
    spec = config.get("continues")
    if spec is None:
        return tasks
    if not isinstance(spec, dict) or set(spec) != {"experiment_id", "frozen_sha256", "completed_task_ids"}:
        raise RuntimeError("continues needs experiment_id, frozen_sha256 and completed_task_ids")
    earlier_id = require_safe_component(spec["experiment_id"])
    done = spec["completed_task_ids"]
    ids = [t["id"] for t in tasks]
    if (earlier_id == config.get("experiment_id") or not isinstance(done, list)
            or any(not isinstance(t, str) for t in done) or done != sorted(set(done)) or set(done) - set(ids)):
        raise RuntimeError("continues must name another experiment and sorted selected task IDs")
    earlier = database.experiment(earlier_id)
    if earlier is None or earlier["configuration_hash"] != spec["frozen_sha256"]:
        raise RuntimeError("continued experiment or its frozen plan not found")
    recorded = database.query("SELECT canonical_json FROM configurations WHERE hash=?", (spec["frozen_sha256"],))
    plan = json.loads(recorded[0]["canonical_json"])
    if digest(plan) != spec["frozen_sha256"]:
        raise RuntimeError("continued frozen plan is corrupt")
    for key in (set(plan) | set(config)) & (CONFIG_KEYS - CONTINUATION_CHANGES):
        if canonical_bytes(plan.get(key)) != canonical_bytes(config.get(key)):
            raise RuntimeError(f"continuation differs from the continued protocol at {key}")
    slots = database.query("SELECT task_id,replication,state,configuration_hash FROM run_slots WHERE experiment_id=?",
                           (earlier_id,))
    replications = config["replications"]
    if ({(s["task_id"], s["replication"]) for s in slots} != {(t, i) for t in ids for i in range(replications)}
            or len(slots) != len(ids) * replications or any(s["configuration_hash"] != spec["frozen_sha256"] for s in slots)):
        raise RuntimeError("continued experiment does not hold the selected tasks and replications")
    if any(s["state"] == "running" for s in slots):
        raise RuntimeError("continued experiment still has a running slot")
    completed = {s["task_id"] for s in slots if s["state"] == "completed"}
    partial = {s["task_id"] for s in slots if s["state"] != "completed"} & completed
    if partial:
        raise RuntimeError(f"tasks completed in only some replications cannot be continued: {sorted(partial)}")
    if sorted(completed) != done:
        raise RuntimeError("completed_task_ids differ from the continued experiment's completed tasks")
    remaining = [t for t in tasks if t["id"] not in completed]
    if not remaining:
        raise RuntimeError("nothing left to continue")
    return remaining


def binding(ids: list[str], manifest: dict[str, Any], phase: str) -> dict[str, Any]:
    return {
        "schema": "uharness.references.v1", "phase": phase, "ids": ids,
        "dataset": {k: manifest[k] for k in ("repository", "revision", "split", "subset",
                                             "private_records", "source_parquet", "task_ids_sha256")},
        "evaluator": EVALUATOR, "settings": EVALUATOR_SETTINGS,
        "network": {
            "evaluator_network": EGRESS_NETWORK, "proxy": EGRESS_PROXY, "proxy_image": EGRESS_IMAGE,
            "proxy_image_id": _read("docker", "inspect", EGRESS_CONTAINER, "--format", "{{.Image}}"),
            "allowlist_sha256": sha256_file(EGRESS_CONFIG / "allowed-urls.txt"),
            "proxy_addon_sha256": sha256_file(EGRESS_CONFIG / "allowlist.py"),
        },
        "evaluator_image_id": _read("docker", "image", "inspect", EVALUATOR, "--format", "{{.Id}}"),
        "driver": sha256_file(Path(__file__).with_name("evaluation.py")),
    }


def make_evidence(root: Path, spec: dict[str, Any], records: Path) -> dict[str, Any]:
    resolved_image_digest(EVALUATOR)
    outcomes = validate_references(root / "reference-work", records, spec["ids"], spec["dataset"]["subset"])
    if sha256_file(records) != spec["dataset"]["private_records"]["sha256"]:
        raise RuntimeError("dataset changed during validation")
    proof = {"binding": spec, "outcomes": outcomes, "created_at": utc_now()}
    key = digest(proof)
    atomic_json(root / "reference-gates" / f"{key}.json", proof)
    return {"reference_sha256": key, "validated": len(outcomes), "failed": list(k for k, v in outcomes.items() if v != "passed")}


def check_evidence(root: Path, spec: dict[str, Any], key: str, approval: str | None,
                   known: dict[str, str] | None = None) -> list[str]:
    """Return failed references to exclude. Known failures listed in the protocol stay scored."""
    proof = json.loads((root / "reference-gates" / f"{require_safe_component(key)}.json").read_bytes())
    if digest(proof) != key or digest(proof["binding"]) != digest(spec):
        raise RuntimeError("reference evidence does not match the selected protocol")
    outcomes = proof["outcomes"]
    if set(outcomes) != set(spec["ids"]) or set(outcomes.values()) - {"passed", "failed"}:
        raise RuntimeError("incomplete reference evidence")
    failed = sorted(k for k, v in outcomes.items() if v == "failed" and k not in (known or {}))
    if approval is not None:
        require_safe_component(approval, "special approval ID")
        if spec["phase"] != "exploratory" or not failed:
            raise RuntimeError("exception permitted only for failed exploratory references")
    if failed and not approval:
        raise RuntimeError("reference validation failed; launch blocked")
    return failed


def _read(*command: str) -> str:
    return subprocess.run(command, cwd=ROOT, text=True, capture_output=True, check=True).stdout.strip()


def _stderr_summary(error: subprocess.CalledProcessError) -> str:
    lines = [line.strip() for line in (error.stderr or "").splitlines() if line.strip()]
    return lines[-1] if lines else f"exit status {error.returncode}"


def agent_compatibility(image_id: str) -> dict[str, str]:
    """Compare installed metadata independently of the image's self-reported lock."""
    common = ("docker", "run", "--rm", "--pull=never", "--network", "none", "--read-only",
              "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--tmpfs", "/tmp")
    probe = (ROOT / "benchmarks/bigcodebench/probe.py").read_text()

    def inspect(image: str) -> str:
        return _read(*common, "--entrypoint", "python3", image, "-B", "-c", probe)

    try:
        expected = inspect(EVALUATOR)
    except subprocess.CalledProcessError as error:
        raise RuntimeError(
            f"failed to inspect pinned evaluator image {EVALUATOR!r}: {_stderr_summary(error)}"
        ) from None
    if not expected.startswith("# Python "):
        raise RuntimeError(f"unexpected probe output from pinned evaluator image {EVALUATOR!r}")
    try:
        actual = inspect(image_id)
    except subprocess.CalledProcessError as error:
        raise RuntimeError(
            f"incompatible agent image {image_id!r}: dependency probe failed ({_stderr_summary(error)}); "
            "rebuild the agent image from the current benchmarks/bigcodebench/Dockerfile.agent"
        ) from None
    if actual != expected:
        raise RuntimeError(
            f"incompatible agent image {image_id!r}: Python or dependency versions differ from pinned evaluator; "
            "rebuild the agent image from the current benchmarks/bigcodebench/Dockerfile.agent"
        )
    try:
        codex = _read(*common, "--entrypoint", "codex", image_id, "--version")
    except subprocess.CalledProcessError as error:
        raise RuntimeError(
            f"incompatible agent image {image_id!r}: Codex version check failed ({_stderr_summary(error)}); "
            "rebuild the agent image from the current benchmarks/bigcodebench/Dockerfile.agent"
        ) from None
    if not codex.endswith(" 0.175.0"):
        raise RuntimeError(
            f"incompatible agent image {image_id!r}: unexpected Codex version {codex!r}; "
            "rebuild the agent image from the current benchmarks/bigcodebench/Dockerfile.agent"
        )
    return {"codex": codex, "python": expected.splitlines()[0], "lock_sha256": sha256_bytes((expected + "\n").encode())}


def source_hash() -> str:
    root = Path(__file__).resolve().parent
    return digest({str(p.relative_to(root)): sha256_file(p) for p in sorted(root.rglob("*.py"))})


def runtime_identity(settings: Settings, agent: str) -> dict[str, Any]:
    """Inspect the running gateway, not a mutable image tag or the host .env alone."""
    if _read("git", "status", "--porcelain"):
        raise RuntimeError("a clean checkout is required")
    gateway = _read("docker", "compose", "ps", "-q", "gateway")
    if not gateway or "\n" in gateway:
        raise RuntimeError("expected one running gateway")
    info = json.loads(_read("docker", "inspect", gateway))[0]
    env = dict(e.split("=", 1) for e in info["Config"]["Env"] if "=" in e)
    effective = Settings.from_env(env)
    for field in ("provider", "provider_base_url", "model", "mode", "source_id", "request_timeout_seconds",
                  "max_request_bytes", "telemetry_failure_policy", "min_free_disk_gib"):
        if getattr(settings, field) != getattr(effective, field):
            raise RuntimeError(f"gateway differs at {field}")
    mounts = {m["Destination"]: m["Source"] for m in info["Mounts"]}
    network = json.loads(_read("docker", "network", "inspect", NETWORK))[0]
    endpoint = info["NetworkSettings"]["Networks"][NETWORK]
    if (not network["Internal"] or "gateway" not in endpoint["Aliases"]
            or set(network["Containers"]) != {info["Id"]}
            or mounts.get(str(effective.data_dir)) != str(settings.data_dir.resolve())):
        raise RuntimeError("gateway network or data mount mismatch")
    source = source_hash()
    if _read("docker", "exec", gateway, "python", "-c",
             "from uharness.protocol import source_hash; print(source_hash())") != source:
        raise RuntimeError("gateway code differs from runner")
    return {
        "commit": _read("git", "rev-parse", "HEAD"), "dirty": False, "source_sha256": source,
        "python": platform.python_version(), "interpreter": sha256_file(Path(sys.executable)),
        "dependencies": {p: version(p) for p in ("httpx", "pyarrow", "PyYAML")},
        "agent": _read("docker", "image", "inspect", agent, "--format", "{{.Id}}"),
        "gateway": info["Image"], "network": NETWORK, "evaluator": resolved_image_digest(EVALUATOR),
        "evaluator_image_id": _read("docker", "image", "inspect", EVALUATOR, "--format", "{{.Id}}"),
        "provider_timeout_seconds": effective.request_timeout_seconds, "max_request_bytes": effective.max_request_bytes,
        "session_timeout_seconds": RunnerEnvironment.session_timeout_seconds, "min_free_disk_gib": effective.min_free_disk_gib,
    }


def frozen_plan(args: Any, settings: Settings, config: dict[str, Any], spec: dict[str, Any],
                tasks: list[dict[str, Any]]) -> dict[str, Any]:
    excluded = check_evidence(settings.data_dir / "trusted", spec, args.reference_sha256,
                              args.approve_exploratory_exception, config.get("known_reference_failures"))
    if args.evaluator_image != EVALUATOR:
        raise RuntimeError("unexpected evaluator image")
    if args.model_catalog.is_symlink() or not args.model_catalog.is_file():
        raise RuntimeError("model catalog must be a regular file")
    gate = json.loads(args.provider_gate.read_bytes())
    if (gate.get("schema_version") != "uharness.provider-gate.v1" or "blocker" in gate
            or gate.get("endpoint") != settings.provider_base_url or gate.get("model") != settings.model
            or not args.confirm_provider_policy
            or any(gate["checks"][k]["status"] != "passed"
                   for k in ("endpoint_and_model", "streaming", "nonstream_usage", "stream_usage"))):
        raise RuntimeError("provider evidence and separate policy confirmation required")
    runtime = runtime_identity(settings, args.agent_image)
    if runtime["evaluator_image_id"] != spec["evaluator_image_id"]:
        raise RuntimeError("evaluator image differs from reference validation")
    probe = agent_compatibility(runtime["agent"])
    return {
        **config, "protocol_version": settings.protocol_version, "runtime": runtime, "agent_probe": probe,
        "seed": int(os.environ.get("UHARNESS_RANDOM_SEED", "0")), "source_id": settings.source_id,
        "codex_sandbox_mode": CODEX_SANDBOX_MODE, "codex_config": render_config(ROOT),
        "model_catalog_sha256": sha256_file(args.model_catalog), "reference": spec,
        "reference_sha256": args.reference_sha256, "provider_gate_sha256": digest(gate),
        "provider_policy_confirmed": True, "exception_approval": args.approve_exploratory_exception,
        "not_evaluated_ids": excluded, "prompts": {t["id"]: sha256_bytes(t["prompt"].encode()) for t in tasks},
    }
