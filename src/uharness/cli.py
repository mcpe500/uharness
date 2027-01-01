"""U-Harness command-line interface for the trusted orchestrator."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Sequence

import yaml

from . import __version__
from .config import Settings, read_secret_file
from .dataset import agent_prompt, prepare_dataset
from .evaluation import EvaluationError, evaluate_solution
from .providers import live as live_provider
from .runner import RunnerEnvironment, SessionRunner
from . import protocol, quota
from .storage.database import Database
from .storage.publication import Publisher
from .util import new_id, sha256_bytes, sha256_file, utc_now

# Stop after this many consecutive sessions without a solution file.
MAX_CONSECUTIVE_NO_SOLUTION = 3


def _settings(args: argparse.Namespace) -> Settings:
    settings = Settings.from_env()
    updates: dict[str, Path] = {}
    if args.data_dir:
        updates["data_dir"] = args.data_dir
    if args.export_dir:
        updates["export_dir"] = args.export_dir
    if updates:
        settings = replace(settings, **updates)
    settings.validate_official_provider()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.export_dir.mkdir(parents=True, exist_ok=True)
    return settings


def _print(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="uharness", description="Trusted baseline U-Harness CLI")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--export-dir", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("doctor", help="Check local configuration and paths")

    prepare = commands.add_parser("prepare", help="Prepare and validate a pinned benchmark dataset")
    prepare.add_argument("--benchmark", default="bigcodebench")
    prepare.add_argument("--subset", choices=["hard", "full"], required=True)
    prepare.add_argument("--split", default="instruct")
    prepare.add_argument("--dataset-repository")
    prepare.add_argument("--dataset-revision")
    prepare.add_argument("--dataset-split")
    prepare.add_argument("--exclude-hard-task-ids", action="store_true")
    prepare.add_argument("--expected-sha256")

    status = commands.add_parser("status", help="Show durable experiment status")
    status.add_argument("--experiment", required=True)

    stop = commands.add_parser("stop", help="Request a safe cooperative stop for an experiment")
    stop.add_argument("--experiment", required=True)

    run = argparse.ArgumentParser(add_help=False)
    run.add_argument("--experiment", required=True)
    run.add_argument("--phase", required=True,
                     choices=["development", "smoke", "pilot", "exploratory", "main"])
    run.add_argument("--config", type=Path, required=True)
    run.add_argument("--subset", choices=["hard", "full"], default="hard")
    run.add_argument("--replications", type=int)
    run.add_argument("--limit", type=int)
    run.add_argument("--dataset-repository")
    run.add_argument("--dataset-revision")
    run.add_argument("--dataset-split")
    run.add_argument("--exclude-hard-task-ids", action="store_true")
    run.add_argument("--expected-sha256")
    run.add_argument("--calibrated", action="store_true", default=True)
    run.add_argument("--parallel", type=int, default=1)
    commands.add_parser("validate-evaluator", parents=[run], help="Validate all selected references offline")
    run.add_argument("--reference-sha256", required=True)
    run.add_argument("--provider-gate", type=Path, required=True)
    run.add_argument("--confirm-provider-policy", action="store_true")
    run.add_argument("--approve-exploratory-exception", metavar="APPROVAL_ID")
    run.add_argument("--model-catalog", type=Path, required=True)
    run.add_argument("--agent-image", default=protocol.AGENT_IMAGE)
    run.add_argument("--evaluator-image", default=protocol.EVALUATOR)
    commands.add_parser("freeze", parents=[run], help="Compute a launch fingerprint without starting an agent")
    run.add_argument("--frozen-sha256", required=True)
    run.add_argument("--provider-key-file", required=True, type=Path)
    run.add_argument("--yes-i-approve-provider-usage", action="store_true")
    run.add_argument("--authorized-full-hard-task-set", action="store_true")

    commands.add_parser("run", parents=[run], help="Start or continue an explicitly authorized campaign")
    commands.add_parser("resume", parents=[run], help="Resume pending durable slots after review or interruption")

    publish = commands.add_parser("publish", help="Publish a consistent read-only research snapshot")
    publish.add_argument("--experiment")
    publish.add_argument("--include-active", action="store_true")
    publish.add_argument(
        "--allow-missing-session-manifests", action="store_true",
        help="Publish a partial snapshot and report sessions whose manifest is missing",
    )
    commands.add_parser("verify", help="Verify published export manifests and blobs")

    provider = commands.add_parser("validate-provider", help="Run an explicitly approved live provider gate")
    provider.add_argument("--provider-key-file", required=True, type=Path)
    provider.add_argument("--yes-i-approve-provider-usage", action="store_true")

    commands.add_parser("serve-gateway", help="Serve the baseline gateway service")
    commands.add_parser("serve-export", help="Serve the authenticated export API service")
    return parser


def _experiment_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        value = yaml.safe_load(handle)
    if not isinstance(value, dict) or not value.get("experiment_id"):
        raise RuntimeError("experiment configuration requires experiment_id")
    return value


def _experiment_rows(settings: Settings, args: argparse.Namespace) -> tuple[list[dict[str, Any]], dict[str, Path], dict[str, Any]]:
    default_revision = settings.dataset_revision if args.subset == "hard" else "b74c0d0bf70d2c0bc459be537895cca163007f1a"
    repository = args.dataset_repository or ("bigcode/bigcodebench-hard" if args.subset == "hard" else "bigcode/bigcodebench")
    revision = args.dataset_revision or default_revision
    split = args.dataset_split or settings.dataset_split
    manifest = prepare_dataset(
        settings.data_dir / "trusted",
        repository=repository,
        revision=revision,
        split=split,
        subset=args.subset,
        expected_sha256=args.expected_sha256,
        offline=args.command != "prepare",
    )
    hard_ids: set[str] = set()
    if args.subset == "full" and args.exclude_hard_task_ids:
        if settings.dataset_revision != Settings.dataset_revision or settings.dataset_split != Settings.dataset_split:
            raise RuntimeError("pilot exclusion requires the pinned Hard dataset")
        hard_manifest = prepare_dataset(
            settings.data_dir / "trusted",
            repository="bigcode/bigcodebench-hard",
            revision=settings.dataset_revision,
            split=settings.dataset_split,
            subset="hard",
            offline=args.command != "prepare",
        )
        hard_root = (
            settings.data_dir / "trusted" / "datasets"
            / hard_manifest["repository"].replace("/", "__")
            / hard_manifest["revision"] / hard_manifest["split"]
        )
        hard_manifest_path = next(hard_root.glob("manifest.json"), None)
        if hard_manifest_path is None:
            raise RuntimeError("prepared Hard manifest not found")
        with hard_manifest_path.open("r", encoding="utf-8") as handle:
            hard_record = json.load(handle)
        hard_private = hard_manifest_path.parent / hard_record["private_records"]["path"]
        for line in hard_private.read_text(encoding="utf-8").splitlines():
            if line:
                task = json.loads(line)
                hard_ids.add(task["task_id"])
    trusted_root = settings.data_dir / "trusted" / "datasets" / repository.replace("/", "__") / revision / split
    manifest_path = next(trusted_root.glob("manifest.json"), None)
    if manifest_path is None:
        raise RuntimeError("prepared manifest not found")
    with manifest_path.open("r", encoding="utf-8") as handle:
        record = json.load(handle)
    if record["task_count"] != manifest["task_count"]:
        raise RuntimeError("prepared manifest disagrees with its records")
    private_path = manifest_path.parent / record["private_records"]["path"]
    rows: list[dict[str, Any]] = []
    paths: dict[str, Path] = {}
    for line in private_path.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        task = json.loads(line)
        if task["task_id"] in hard_ids:
            continue
        paths[task["task_id"]] = private_path
        rows.append({
            "id": task["task_id"],
            "benchmark": "bigcodebench",
            "subset": args.subset,
            "split": "instruct",
            "prompt_sha256": sha256_bytes(agent_prompt(task).encode()),
            "metadata": {"entry_point": task["entry_point"], "libs": task.get("libs")},
            "prompt": agent_prompt(task),
        })
    if not rows:
        raise RuntimeError("selected dataset task set is empty")
    return rows, paths, manifest


def _stop_path(settings: Settings, experiment_id: str) -> Path:
    return settings.data_dir / "stop" / f"{experiment_id}.json"


def _stop_requested(settings: Settings, experiment_id: str) -> bool:
    return _stop_path(settings, experiment_id).exists()


def _validate_run_authorization(args: argparse.Namespace, row_count: int) -> None:
    if not args.yes_i_approve_provider_usage:
        raise RuntimeError("explicit owner approval required: --yes-i-approve-provider-usage")
    if args.subset == "hard" and row_count != 148:
        raise RuntimeError("Hard task set must contain 148 BigCodeBench tasks")
    if args.parallel != 1:
        raise RuntimeError("v0.1.0 orchestrator currently enforces concurrency one")
    if args.subset == "hard" and args.limit is None and not args.authorized_full_hard_task_set:
        raise RuntimeError("full 148-task Hard campaign requires --authorized-full-hard-task-set")
    if args.subset == "full" and args.limit is None and args.phase != "main":
        raise RuntimeError("non-Hard pilot requires --limit")


def _doctor(args: argparse.Namespace, settings: Settings) -> int:
    _print({
        "status": "ok",
        "version": __version__,
        "source_id": settings.source_id,
        "provider": {"provider": "zai", "model": "glm-5.3-flash", "base_url": "https://api.z.ai/api/v1"},
        "development_pc": {"benchmark_execution": "prohibited", "provider_calls": "prohibited", "docker_builds": "prohibited"},
        "next_steps": [
            "Install Docker Engine and Compose v2 on the target Ubuntu 24.04 host.",
            "Copy .env.example to a local secret-guarded .env.",
            "Set ZAI_API_KEY_FILE and EXPORT_TOKEN_FILE.",
            "Run uharness prepare --subset hard and a non-Hard pilot.",
            "Run uharness validate-provider only with explicit approval.",
        ],
    })
    return 0


def _prepare(args: argparse.Namespace, settings: Settings) -> int:
    rows, _, manifest = _experiment_rows(settings, args)
    _print({"status": "prepared", "tasks": len(rows), **manifest})
    return 0


def _status(args: argparse.Namespace, settings: Settings) -> int:
    database = _database(settings)
    experiment = database.experiment(args.experiment)
    if experiment is None:
        _print({"status": "not_found", "experiment_id": args.experiment})
        return 1
    _print({
        "experiment": experiment,
        "assessment": database.experiment_summary(args.experiment),
        "source_coverage": database.coverage(),
        "stop_requested": _stop_requested(settings, args.experiment),
    })
    return 0


def _stop(args: argparse.Namespace, settings: Settings) -> int:
    path = _stop_path(settings, args.experiment)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema_version": "uharness.stop.v1", "experiment_id": args.experiment,
               "requested_at": utc_now(), "stop_id": new_id("stop")}
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    _print({"status": "stop_requested", "experiment_id": args.experiment, "path": str(path)})
    return 0


def _validate_provider(args: argparse.Namespace, settings: Settings) -> int:
    if not args.yes_i_approve_provider_usage:
        raise RuntimeError("explicit owner approval required: --yes-i-approve-provider-usage")
    api_key = read_secret_file(args.provider_key_file)
    result = live_provider.validate_live(settings.provider_base_url, api_key, settings.data_dir / "trusted" / "provider-gates")
    _print(result)
    return 0 if "blocker" not in result else 1


def _publish(args: argparse.Namespace, settings: Settings) -> int:
    database = _database(settings)
    publisher = Publisher(database, settings.data_dir / "artifacts", settings.export_dir, settings.min_free_disk_gib)
    result = publisher.publish(
        include_active=args.include_active,
        allow_missing_session_manifests=args.allow_missing_session_manifests,
        experiment_id=args.experiment,
    )
    _print({"export_id": result.manifest["export_id"], "created": result.created,
            "content_fingerprint": result.manifest["content_fingerprint"],
             "completeness": result.manifest["completeness"],
             "assessment": result.manifest["assessment"], "usage": result.manifest["usage"],
            "missing_session_manifests": result.manifest.get("missing_session_manifests", []),
            "coverage": result.manifest["coverage"]})
    return 0


def _verify(args: argparse.Namespace, settings: Settings) -> int:
    export_root = settings.export_dir
    latest_path = export_root / "latest.json"
    if not latest_path.is_file():
        _print({"status": "no_export", "export_dir": str(export_root)})
        return 1
    import sqlite3
    from .util import sha256_file
    with latest_path.open("r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    checked = 0
    # Older exports also listed the database in files.
    entries = [manifest["database"], *(f for f in manifest["files"] if f != manifest["database"])]
    for entry in entries:
        blob = export_root / "blobs" / "sha256" / entry["sha256"][:2] / entry["sha256"]
        if not blob.is_file() or blob.stat().st_size != entry["bytes"] or sha256_file(blob) != entry["sha256"]:
            _print({"status": "failed", "path": entry["path"], "sha256": entry["sha256"]})
            return 1
        checked += 1
    database_blob = export_root / "blobs" / "sha256" / manifest["database"]["sha256"][:2] / manifest["database"]["sha256"]
    connection = sqlite3.connect(f"file:{database_blob}?mode=ro", uri=True)
    try:
        quick_check = connection.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        connection.close()
    if quick_check != "ok":
        _print({"status": "failed", "reason": "SQLite quick_check", "result": quick_check})
        return 1
    _print({"status": "ok", "export_id": manifest["export_id"], "files": checked,
            "completeness": manifest["completeness"], "assessment": manifest.get("assessment"),
            "usage": manifest.get("usage"),
            "database": {"sha256": manifest["database"]["sha256"], "quick_check": quick_check},
            "coverage": manifest["coverage"]})
    return 0


def _database(settings: Settings) -> Database:
    return Database(settings.data_dir / "uharness.sqlite", settings.source_id)


def _serve(args: argparse.Namespace) -> int:
    if args.command == "serve-gateway":
        from .gateway.server import main
    else:
        from .export_api.server import main
    main()
    return 0


def _run_like(args: argparse.Namespace, settings: Settings) -> int:
    config = _experiment_config(args.config)
    rows, private_paths, dataset_manifest = _experiment_rows(settings, args)
    tasks = protocol.select_tasks(args, config, rows, dataset_manifest, settings)
    ids = [task["id"] for task in tasks]
    spec = protocol.binding(ids, dataset_manifest, args.phase)
    if args.command == "validate-evaluator":
        result = protocol.make_evidence(settings.data_dir / "trusted", spec, private_paths[ids[0]])
        _print(result)
        return int(bool(result["failed"]))
    if args.command != "freeze":
        _validate_run_authorization(args, len(rows))
    # A continuation keeps the reference evidence of the whole selection but runs only the rest.
    if "continues" in config:
        tasks = protocol.continuation_tasks(config, tasks, _database(settings))
        ids = [task["id"] for task in tasks]
    configuration = protocol.frozen_plan(args, settings, config, spec, tasks)
    fingerprint = protocol.digest(configuration)
    if args.command == "freeze":
        _print({"frozen_sha256": fingerprint, "runtime": configuration["runtime"], "task_count": len(tasks)})
        return 0
    if fingerprint != args.frozen_sha256:
        raise RuntimeError("effective launch fingerprint differs from frozen plan")
    replications = config["replications"]
    database = _database(settings)
    experiment = database.experiment(args.experiment)
    if args.command == "resume" and experiment is None:
        raise RuntimeError("cannot resume an experiment that does not exist")
    if experiment is None:
        database.create_experiment(
            args.experiment, args.phase, configuration, tasks, replications,
            dataset_manifest["revision"], dataset_manifest["source_parquet"]["sha256"], configuration["seed"],
            settings.protocol_version,
        )
    else:
        if args.phase != experiment["phase"]:
            raise RuntimeError("phase differs from the recorded experiment configuration")
        recorded = database.query(
            "SELECT canonical_json FROM configurations WHERE hash=?",
            (experiment["configuration_hash"],),
        )
        if (not recorded or experiment["configuration_hash"] != fingerprint
                or experiment["protocol_version"] != settings.protocol_version
                or experiment["random_seed"] != configuration["seed"]
                or experiment["dataset_revision"] != dataset_manifest["revision"]
                or experiment["dataset_checksum"] != dataset_manifest["source_parquet"]["sha256"]
                or protocol.digest(json.loads(recorded[0]["canonical_json"])) != fingerprint):
            raise RuntimeError("stored experiment differs from frozen plan; resume rejected")
        slots = database.query("SELECT task_id,replication,configuration_hash FROM run_slots WHERE experiment_id=?",
                               (args.experiment,))
        if {(s["task_id"], s["replication"], s["configuration_hash"]) for s in slots} != {
            (task, i, fingerprint) for task in ids for i in range(replications)
        }:
            raise RuntimeError("stored task set differs from frozen plan")
        if args.phase in {"main", "pilot", "exploratory"} and database.has_evaluation_error(args.experiment):
            raise RuntimeError("previous evaluation failure blocks continuation of this experiment")

    active = database.query(
        "SELECT id FROM run_slots WHERE experiment_id=? AND state='running' LIMIT 1",
        (args.experiment,),
    )
    if active:
        raise RuntimeError(
            "experiment has a running slot; verify the prior process and container have stopped "
            "and review recovery before continuing"
        )

    environment = RunnerEnvironment(
        provider_key=read_secret_file(args.provider_key_file),
        validated_model_catalog=args.model_catalog,
        docker_network=config.get("docker_network", "uharness-qwen-agent-internal"),
        agent_image=configuration["runtime"]["agent"],
        plan=configuration,
    )
    runner = SessionRunner(settings, database, Path(__file__).resolve().parents[2])
    task_map = {row["id"]: row for row in tasks}
    private_path_for = {row["id"]: private_paths[row["id"]] for row in rows if row["id"] in private_paths}
    results = []
    consecutive_no_solution = 0
    database.finalize_no_solution_slots(args.experiment)
    while True:
        if _stop_requested(settings, args.experiment):
            # Each request stops one invocation; a leftover marker would block every resume.
            _stop_path(settings, args.experiment).unlink()
            _print({"status": "stopped", "experiment_id": args.experiment, "completed_sessions": len(results),
                    "experiment": database.experiment_summary(args.experiment)})
            return 0
        slot = database.next_slot(args.experiment)
        if slot is None:
            break
        task = task_map.get(slot["task_id"])
        if task is None:
            raise RuntimeError(f"durable slot references unknown task {slot['task_id']}")
        if (task["id"] in configuration["not_evaluated_ids"] or slot["configuration_hash"] != fingerprint
                or protocol.runtime_identity(settings, args.agent_image) != configuration["runtime"]
                or args.model_catalog.is_symlink()
                or sha256_file(args.model_catalog) != configuration["model_catalog_sha256"]
                or sha256_file(private_path_for[task["id"]]) != spec["dataset"]["private_records"]["sha256"]):
            raise RuntimeError("runtime or dataset changed before attempt")
        prior = database.slot_attempts(slot["id"])
        result = runner.run_session(args.experiment, slot, task, environment=environment,
                                    retry_of=prior[-1]["id"] if prior else None)
        evaluation_result = None
        if result.get("state") == "telemetry_failed":
            # Fail-closed: durable recording is broken, so stop spending provider credit.
            _print({
                "status": "blocked",
                "reason": "telemetry_persistence_failure",
                "experiment_id": args.experiment,
                "slot_id": slot["id"],
                "session_id": result["session_id"],
                "experiment": database.experiment_summary(args.experiment),
            })
            return 1
        refusal = (quota.refused(database, result["session_id"])
                   if configuration.get("wait_for_provider_quota") else None)
        if refusal is None and result.get("solution_sha256") is None:
            # One task without a solution is a final failed attempt, not a campaign failure.
            # Several in a row point to a broken pipeline, so stop spending provider credit.
            consecutive_no_solution += 1
            if consecutive_no_solution >= MAX_CONSECUTIVE_NO_SOLUTION:
                _print({
                    "status": "blocked",
                    "reason": "consecutive_sessions_without_solution",
                    "count": consecutive_no_solution,
                    "experiment_id": args.experiment,
                    "slot_id": slot["id"],
                    "session_id": result["session_id"],
                    "experiment": database.experiment_summary(args.experiment),
                })
                return 1
        elif refusal is None:
            consecutive_no_solution = 0
        solution_path = settings.data_dir / "artifacts" / "experiments" / args.experiment / "sessions" / result["session_id"] / "0" / "solution.py"
        evaluation_error: str | None = None
        if result.get("solution_sha256"):
            if not solution_path.is_file() or sha256_file(solution_path) != result["solution_sha256"]:
                raise RuntimeError("captured solution missing or changed; evaluation blocked")
            try:
                evaluation_result = evaluate_solution(
                    database,
                    settings.data_dir / "artifacts",
                    settings.data_dir / "runtime",
                    args.experiment,
                    result["session_id"],
                    task["id"],
                    args.subset,
                    private_path_for[task["id"]],
                    solution_path.read_bytes(),
                    args.evaluator_image,
                    records_sha256=spec["dataset"]["private_records"]["sha256"],
                    known_reference_failure=task["id"] in configuration.get("known_reference_failures", {}),
                )
            except EvaluationError as error:
                # The failed evaluation is already recorded as not_evaluated with its error.
                # The reference gate cannot silently degrade during scored runs.
                evaluation_error = str(error)
                if args.phase in {"main", "pilot", "exploratory"}:
                    _print({"status": "blocked", "reason": "evaluation_error",
                            "session_id": result["session_id"], "detail": evaluation_error})
                    return 1
        attempts = database.slot_attempts(slot["id"])
        infrastructure = result.get("termination") in {"process_restart", "telemetry_persistence_failure"}
        if infrastructure and len(attempts) <= 1 and args.phase in {"main", "exploratory", "pilot"}:
            database.mark_slot_retry_pending(slot["id"])
        if refusal is not None:
            # A solution left by a cut session was scored above, but it is not finished work.
            reset = quota.requeue(database, settings.data_dir, args.experiment, result["session_id"], refusal)
            quota.wait(reset, lambda: _stop_requested(settings, args.experiment))
        results.append({"slot_id": slot["id"], **result, "evaluation": evaluation_result,
                        "evaluation_error": evaluation_error})
    _print({"status": "finished", "experiment_id": args.experiment, "sessions": len(results),
            "experiment": database.experiment_summary(args.experiment),
            "coverage": database.coverage(), "results": results})
    return 0


def _cli(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command in {"run", "resume", "validate-evaluator", "freeze"} and not args.data_dir and not os.environ.get("HOST_DATA_DIR"):
        raise RuntimeError(
            "run and resume require HOST_DATA_DIR or --data-dir; use the same host directory "
            "mounted by the gateway, and export .env variables before starting the CLI"
        )
    settings = _settings(args)
    if args.command == "doctor":
        return _doctor(args, settings)
    if args.command == "prepare":
        return _prepare(args, settings)
    if args.command == "status":
        return _status(args, settings)
    if args.command == "stop":
        return _stop(args, settings)
    if args.command in {"run", "resume", "validate-evaluator", "freeze"}:
        return _run_like(args, settings)
    if args.command == "publish":
        return _publish(args, settings)
    if args.command == "verify":
        return _verify(args, settings)
    if args.command == "validate-provider":
        return _validate_provider(args, settings)
    if args.command in {"serve-gateway", "serve-export"}:
        return _serve(args)
    raise RuntimeError(f"unhandled command {args.command}")


def main(argv: Sequence[str] | None = None) -> int:
    os.umask(0o007)
    try:
        return _cli(argv)
    except KeyboardInterrupt:
        print("uharness: stopped", file=sys.stderr)
        return 130
    except Exception as error:
        print(f"uharness: error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
