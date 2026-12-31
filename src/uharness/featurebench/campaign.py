"""FeatureBench slots: one official `fb infer` and one official `fb eval` per session.

Run with the Python that has `featurebench` installed, so `fb` and the dataset loader are
available; the storage code it shares with the BigCodeBench runner uses only the standard
library.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml

from .. import PROTOCOL_VERSION
from ..config import BASELINE_MODEL, REASONING_EFFORT, Settings
from ..disk import ensure_free_disk
from ..security import Redactor
from ..storage.artifacts import SessionArtifacts
from ..storage.database import Database
from ..util import atomic_json, canonical_bytes, sha256_bytes, sha256_file, utc_now
from .pack import pack_session, unpack_session
from . import DATASET_REPOSITORY, DATASET_REVISION, DATASET_SPLIT, FEATUREBENCH_VERSION

ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = ROOT / "configs/codex/config.toml.template"
# The second model has its own catalog, kept outside the repository with its endpoint settings.
CATALOG = Path(os.environ.get("UHARNESS_MODEL_CATALOG") or ROOT / "configs/codex/models.json")
FAILED_CALL_STATES = {"stream_interrupted", "provider_error", "transport_error", "client_disconnected",
                      "response_failed", "response_incomplete"}
# Z.ai answers HTTP 429 "Usage limit reached for 5 hour. Your limit will reset at
# 2026-12-29 13:59:25" when the plan quota is used up; the time is China Standard Time.
RATE_LIMIT_RESET = re.compile(r"reset at (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
PROVIDER_TIMEZONE = datetime.timezone(datetime.timedelta(hours=8))
RATE_LIMIT_MARGIN_SECONDS = 120
RATE_LIMIT_DEFAULT_WAIT_SECONDS = 900
RATE_LIMIT_MAX_WAIT_SECONDS = 5 * 3600 + 900
# The plan also has a weekly limit; when the provider gives its reset time, wait for it
# (up to 8 days) rather than waking early and spending another attempt on a refusal.
RATE_LIMIT_MAX_KNOWN_WAIT_SECONDS = 8 * 86400
MAX_RATE_LIMITED_ATTEMPTS = 6
IMAGE_PULL_ATTEMPTS = 30
IMAGE_PULL_RETRY_SECONDS = 60
IMAGE_PULL_MIN_FREE_GIB = 40
# The provider's answer stream or the connection to it broke off before the turn ended:
# the session stopped for a reason outside the model's work on the task.
INTERRUPTED_CALL_STATES = {"stream_interrupted", "transport_error"}
EXPECTED = {
    "schema_version": "uharness.experiment.v1", "benchmark": "featurebench", "harness": "featurebench-official",
    "featurebench_version": FEATUREBENCH_VERSION, "dataset_repository": DATASET_REPOSITORY,
    "dataset_revision": DATASET_REVISION, "dataset_split": DATASET_SPLIT, "level": 1, "mode": "baseline",
    "concurrency": 1, "provider": os.environ.get("CLOUD_PROVIDER", "zai"), "model": BASELINE_MODEL, "codex_version": "0.175.0",
    "reasoning_effort": REASONING_EFFORT, "reasoning_summary": "none", "provider_request_retries": 0,
    "provider_stream_retries": 0, "web_search": "disabled", "additional_compression": False,
    "local_slm": False, "intelligent_routing": False,
}
ALLOWED = set(EXPECTED) | {"experiment_id", "phase", "replications", "task_ids", "session_timeout_seconds",
                           "gateway_host_port", "remove_image_after_use", "known_reference_failures",
                           "launch_requires", "pack_finished_sessions",
                           "exclude_reference_failures", "wait_for_provider_quota", "apt_mirror"}


def load_config(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    if not isinstance(config, dict) or set(config) - ALLOWED:
        raise RuntimeError(f"unsupported FeatureBench configuration keys: {sorted(set(config or {}) - ALLOWED)}")
    for key, value in EXPECTED.items():
        if canonical_bytes(config.get(key)) != canonical_bytes(value):
            raise RuntimeError(f"protocol mismatch: {key}")
    if config.get("phase") not in {"pilot", "main", "exploratory"}:
        raise RuntimeError("phase must be pilot, main or exploratory")
    count = config.get("replications")
    if type(count) is not int or count < 1:
        raise RuntimeError("replications must be a positive integer")
    gates = config.get("launch_requires", {})
    if gates != {"reference_solution_gate": True, "provider_policy_approval": True}:
        raise RuntimeError("required launch gates cannot be disabled")
    known = config.get("known_reference_failures", {})
    if not isinstance(known, dict) or any(not isinstance(v, str) or not v.strip() for v in known.values()):
        raise RuntimeError("known_reference_failures must map task IDs to reasons")
    return config


def infer_config_toml(codex_version: str) -> str:
    """The minimum config.toml fb infer requires in its working directory.

    The key and base URL come from the command line; the Codex reasoning settings come
    from the U-Harness Codex config, not from this file.
    """
    return (f'[dataset]\nrevision = "{DATASET_REVISION}"\n\n'
            f'[infer_config.codex]\nCODEX_VERSION = "{codex_version}"\n')


def fb_binary() -> Path:
    path = Path(sys.executable).with_name("fb")
    if not path.is_file():
        raise RuntimeError(f"fb not found next to {sys.executable}; run with the FeatureBench Python")
    return path


def select_rows(rows: list[dict[str, Any]], config: dict[str, Any]) -> list[dict[str, Any]]:
    """The fast split, optionally narrowed to listed IDs, ordered so tasks sharing an image run together."""
    rows = [r for r in rows if r["instance_id"].endswith(".lv1")]
    wanted = config.get("task_ids")
    if wanted is not None:
        by_id = {r["instance_id"]: r for r in rows}
        missing = [i for i in wanted if i not in by_id]
        if missing or len(set(wanted)) != len(wanted):
            raise RuntimeError(f"task_ids must be distinct Level 1 tasks of the split: {missing}")
        rows = [by_id[i] for i in wanted]
    known = set(config.get("known_reference_failures", {}))
    if known - {r["instance_id"] for r in rows}:
        raise RuntimeError("known_reference_failures must name selected tasks")
    return sorted(rows, key=lambda r: (r["image_name"], r["instance_id"]))


def dataset_checksum(rows: list[dict[str, Any]]) -> str:
    return sha256_bytes(canonical_bytes([{k: r[k] for k in sorted(r)} for r in rows]))


def load_rows() -> list[dict[str, Any]]:
    from datasets import load_dataset

    return [dict(r) for r in load_dataset(DATASET_REPOSITORY, split=DATASET_SPLIT, revision=DATASET_REVISION)]


def termination(result: dict[str, Any] | None, last_call: dict[str, Any]) -> str:
    """Name why a session ended, in the BigCodeBench runner's vocabulary."""
    if result is None:
        return "infer_output_missing"
    if (result.get("model_patch") or "").strip():
        return "codex_exit" if result.get("success") else "codex_exit_with_patch"
    error = str(result.get("error") or "")
    if "TIMEOUT" in error.upper():
        return "session_timeout"
    if last_call.get("finish_reason") == "max_output_tokens":
        return "output_budget_exhausted"
    if last_call.get("status") in FAILED_CALL_STATES:
        return last_call["status"]
    return "solution_missing" if result.get("success") else "codex_exit_nonzero"


def report_outcome(report: dict[str, Any], instance_id: str) -> tuple[str, str | None]:
    """Pass or fail from an official per-instance report.json; an error report is an infrastructure error."""
    entry = report.get(instance_id)
    if not isinstance(entry, dict):
        return "not_evaluated", "report has no entry for the task"
    if entry.get("error"):
        return "not_evaluated", str(entry["error"])[:2000]
    return ("pass" if entry.get("resolved") is True else "fail"), None


def _single(paths: list[Path], what: str) -> Path:
    if len(paths) != 1:
        raise RuntimeError(f"expected one {what}, found {len(paths)}")
    return paths[0]


class Campaign:
    def __init__(self, settings: Settings, config: dict[str, Any]) -> None:
        self.settings = settings
        self.config = config
        self.database = Database(settings.data_dir / "uharness.sqlite", settings.source_id)
        self.experiment_id = config["experiment_id"]
        self.port = int(config.get("gateway_host_port", 18080))
        self.trusted = settings.data_dir / "trusted" / "featurebench" / self.experiment_id
        self.runtime = settings.data_dir / "runtime" / "featurebench" / self.experiment_id

    # Reference gate: the official gold patches must pass on this machine before any paid session.
    def validate(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        work = self.runtime / "gold"
        work.mkdir(parents=True, exist_ok=True)
        results = {}
        for index, row in enumerate(rows):
            instance = row["instance_id"]
            ensure_free_disk(self.settings.data_dir, self.settings.min_free_disk_gib)
            subprocess.run([str(fb_binary()), "eval", "-p", "gold", "--dataset", DATASET_REPOSITORY,
                            "--data-version", DATASET_REVISION, "--split", DATASET_SPLIT, "--task-id", instance,
                            "--n-concurrent", "1"], cwd=work, check=False)
            reports = list((work / "runs" / "gold" / "eval_outputs" / instance).glob("attempt-*/report.json"))
            outcome, error = (report_outcome(json.loads(_single(reports, "gold report").read_text()), instance)
                              if len(reports) == 1 else ("not_evaluated", f"{len(reports)} gold reports"))
            results[instance] = {"outcome": outcome, "error": error}
            following = rows[index + 1]["image_name"] if index + 1 < len(rows) else None
            if self.config.get("remove_image_after_use") and following != row["image_name"]:
                subprocess.run(["docker", "rmi", row["image_name"]], check=False)
        known = set(self.config.get("known_reference_failures", {}))
        failed = sorted(i for i, r in results.items() if r["outcome"] != "pass")
        evidence = {"experiment_id": self.experiment_id, "dataset_revision": DATASET_REVISION,
                    "featurebench_version": FEATUREBENCH_VERSION, "results": results,
                    "failed": failed, "unexpected_failures": sorted(set(failed) - known)}
        self.trusted.mkdir(parents=True, exist_ok=True)
        atomic_json(self.trusted / "reference.json", evidence, overwrite=True)
        return evidence

    def reference_failure(self, instance: str, result: dict[str, Any]) -> dict[str, Any]:
        """Why the official gold patch failed, read from the official evaluation output."""
        attempts = sorted((self.runtime / "gold" / "runs" / "gold" / "eval_outputs" / instance).glob("attempt-*"))
        record: dict[str, Any] = {"gold_outcome": result.get("outcome"), "gold_error": result.get("error"),
                                  "failed_tests": {}, "error_lines": []}
        if attempts and (attempts[-1] / "report.json").is_file():
            report = json.loads((attempts[-1] / "report.json").read_text(encoding="utf-8")).get(instance, {})
            status = report.get("tests_status") or {}
            record["failed_tests"] = {kind: (status.get(kind) or {}).get("failure", [])
                                      for kind in ("FAIL_TO_PASS", "PASS_TO_PASS")}
            record["f2p_pass_rate"] = report.get("pass_rate")
        lines: list[str] = []
        text = ""
        for output in sorted(attempts[-1].glob("test_output*.txt")) if attempts else []:
            content = output.read_text(encoding="utf-8", errors="replace")
            text += content
            lines += [line.strip() for line in content.splitlines() if line.startswith("E   ")]
        record["error_lines"] = sorted(set(lines))[:10]
        if "leap-second file is expired" in text:
            record["cause"] = ("astropy leap-second file in the official image is past its expiry date; "
                               "the repository's pytest settings turn the IERSStaleWarning into an error and "
                               "block the download of a newer file")
        else:
            record["cause"] = "not determined automatically; see error_lines and failed_tests"
        return record

    def prepare(self, rows: list[dict[str, Any]]) -> str:
        evidence_path = self.trusted / "reference.json"
        if not evidence_path.is_file():
            raise RuntimeError("run validate first: the reference gate has no evidence")
        evidence = json.loads(evidence_path.read_text())
        if set(evidence["results"]) != {r["instance_id"] for r in rows}:
            raise RuntimeError("reference evidence does not cover exactly the selected tasks")
        excluded: dict[str, Any] = {}
        if self.config.get("exclude_reference_failures"):
            # Only tasks whose official gold patch failed may be left out, every one of them is,
            # and each keeps its reason; a task cannot be dropped for any other reason here.
            excluded = {i: self.reference_failure(i, evidence["results"][i]) for i in sorted(evidence["failed"])}
        elif evidence["unexpected_failures"]:
            raise RuntimeError(f"reference gate failed: {evidence['unexpected_failures']}")
        kept = [r for r in rows if r["instance_id"] not in excluded]
        if not kept:
            raise RuntimeError("no task left after excluding reference failures")
        exclusion = {"experiment_id": self.experiment_id, "recorded_at": utc_now(),
                     "reference_sha256": sha256_file(evidence_path), "selected": len(rows),
                     "kept": len(kept), "excluded": excluded}
        atomic_json(self.trusted / "excluded.json", exclusion, overwrite=True)
        configuration = {**self.config, "reference_sha256": sha256_file(evidence_path),
                         "codex_template_sha256": sha256_file(TEMPLATE), "model_catalog_sha256": sha256_file(CATALOG),
                         "excluded_tasks": {i: r["cause"] for i, r in excluded.items()},
                         "excluded_sha256": sha256_file(self.trusted / "excluded.json"),
                         "task_order": [r["instance_id"] for r in kept]}
        tasks = [{"id": r["instance_id"], "benchmark": "featurebench", "subset": DATASET_SPLIT, "split": "lv1",
                  "prompt_sha256": sha256_bytes(r["problem_statement"].encode("utf-8")),
                  "metadata": {"image_name": r["image_name"], "repo": r["repo"]}} for r in kept]
        return self.database.create_experiment(
            self.experiment_id, self.config["phase"], configuration, tasks, self.config["replications"],
            DATASET_REVISION, dataset_checksum(kept), 0, PROTOCOL_VERSION)

    def _slot_image(self, slot: dict[str, Any]) -> str:
        row = self.database.query("SELECT metadata_json FROM tasks WHERE id=?", (slot["task_id"],))[0]
        return json.loads(row["metadata_json"])["image_name"]

    def ensure_image(self, image: str) -> None:
        """Have the task image before the session starts, so a slow download never uses session time."""
        for attempt in range(IMAGE_PULL_ATTEMPTS):
            if subprocess.run(["docker", "image", "inspect", image], check=False, capture_output=True).returncode == 0:
                return
            ensure_free_disk(self.settings.data_dir, IMAGE_PULL_MIN_FREE_GIB)
            if attempt:
                time.sleep(IMAGE_PULL_RETRY_SECONDS)
            subprocess.run(["docker", "pull", "-q", image], check=False)
        raise RuntimeError(f"task image could not be pulled: {image}")

    def run(self) -> dict[str, Any]:
        if self.database.experiment(self.experiment_id) is None:
            raise RuntimeError("run prepare first")
        self.database.reconcile_stale(self.experiment_id)
        sessions = 0
        self.pack_finished()
        while (slot := self.database.next_slot(self.experiment_id)) is not None:
            if (self.settings.data_dir / "stop" / self.experiment_id).exists():
                return {"status": "stopped", "sessions": sessions}
            ensure_free_disk(self.settings.data_dir, self.settings.min_free_disk_gib)
            image = self._slot_image(slot)
            self.ensure_image(image)
            outcome = self.run_slot(slot)
            sessions += 1
            reset = self.rate_limited(outcome)
            self.pack_finished()
            if reset is not False and not self.wait_for_quota(reset):
                return {"status": "stopped", "sessions": sessions}
            following = self.database.next_slot(self.experiment_id)
            if self.config.get("remove_image_after_use") and (following is None or self._slot_image(following) != image):
                subprocess.run(["docker", "rmi", image], check=False)
        return {"status": "finished", "sessions": sessions, "summary": self.database.experiment_summary(self.experiment_id)}

    def _last_call(self, session_id: str) -> dict[str, Any] | None:
        rows = self.database.query(
            """SELECT m.http_status,m.status,m.response_ref FROM model_calls m JOIN requests r ON r.id=m.request_id
               WHERE r.session_id=? ORDER BY r.sequence DESC, m.attempt DESC LIMIT 1""", (session_id,))
        return rows[0] if rows else None

    def rate_limited(self, outcome: dict[str, Any]) -> datetime.datetime | None | bool:
        """Requeue a slot whose session the provider's quota stopped, and say until when to wait.

        The quota is a property of the account, not of the model's work on the task, so a
        session it cuts short is an infrastructure failure: its slot runs again from the
        start as a new attempt, and the cut session stays in the history. Returns False
        when the provider did not refuse, else the reset time (None if it was not given).
        """
        # A 429 can also cut a session after Codex has written part of a patch; that patch was
        # graded, but it is not the model's finished work, so the slot runs again all the same.
        if not self.config.get("wait_for_provider_quota"):
            return False
        call = self._last_call(outcome["session_id"])
        if not call or call["http_status"] != 429:
            return False
        slot_id = self.database.session(outcome["session_id"])["slot_id"]
        attempts = self.database.slot_attempts(slot_id)
        requeued = len(attempts) < MAX_RATE_LIMITED_ATTEMPTS
        if requeued:
            self.database.mark_slot_retry_pending(slot_id)
        message, reset = "", None
        base = (self.settings.data_dir / "artifacts" / "experiments" / self.experiment_id / "sessions"
                / outcome["session_id"] / "0")
        response = base / call["response_ref"] if call["response_ref"] else None
        if response is not None and response.is_file():
            message = response.read_text(encoding="utf-8", errors="replace")[:2000]
            found = RATE_LIMIT_RESET.search(message)
            if found:
                reset = datetime.datetime.strptime(found.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=PROVIDER_TIMEZONE)
        record = {"recorded_at": utc_now(), "session_id": outcome["session_id"], "slot_id": slot_id,
                  "attempt": len(attempts), "requeued": requeued, "reset_at": reset.isoformat() if reset else None,
                  "provider_message": message}
        with (self.trusted / "rate-limited.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
        print(json.dumps({"rate_limited": record}, sort_keys=True), flush=True)
        return reset

    def wait_for_quota(self, reset: datetime.datetime | None) -> bool:
        """Sleep until the provider quota resets; False when the stop file appears first."""
        if reset is None:
            seconds = RATE_LIMIT_DEFAULT_WAIT_SECONDS
        else:
            now = datetime.datetime.now(datetime.timezone.utc)
            seconds = (reset - now).total_seconds() + RATE_LIMIT_MARGIN_SECONDS
        limit = RATE_LIMIT_MAX_WAIT_SECONDS if reset is None else RATE_LIMIT_MAX_KNOWN_WAIT_SECONDS
        deadline = time.monotonic() + max(60, min(seconds, limit))
        stop = self.settings.data_dir / "stop" / self.experiment_id
        while (left := deadline - time.monotonic()) > 0:
            if stop.exists():
                return False
            time.sleep(min(60, left))
        return True

    def requeue_rate_limited(self) -> list[dict[str, Any]]:
        """Put back slots whose latest session the provider cut with HTTP 429, with or without a patch."""
        rows = self.database.query(
            """SELECT r.id AS slot_id, s.id AS session_id, s.attempt, r.state FROM run_slots r JOIN sessions s ON s.slot_id=r.id
               WHERE r.experiment_id=? AND r.state IN ('incomplete','completed')
                 AND s.attempt=(SELECT MAX(attempt) FROM sessions WHERE slot_id=r.id)
               ORDER BY r.created_at, r.id""", (self.experiment_id,))
        done = []
        for row in rows:
            call = self._last_call(row["session_id"])
            if call and call["http_status"] == 429 and row["attempt"] < MAX_RATE_LIMITED_ATTEMPTS:
                self.database.mark_slot_retry_pending(row["slot_id"])
                done.append(dict(row))
        if done:
            atomic_json(self.trusted / f"requeued-rate-limited-{utc_now().replace(':', '')}.json",
                        {"experiment_id": self.experiment_id, "recorded_at": utc_now(),
                         "reason": "provider answered HTTP 429 (plan quota reached) and cut the session; a patch it left, if any, is not the model's finished work",
                         "slots": done})
        return done

    def requeue_interrupted(self) -> list[dict[str, Any]]:
        """Put back incomplete slots whose latest session stopped because the provider's stream broke off."""
        rows = self.database.query(
            """SELECT r.id AS slot_id, s.id AS session_id, s.attempt, s.termination FROM run_slots r
               JOIN sessions s ON s.slot_id=r.id
               WHERE r.experiment_id=? AND r.state='incomplete'
                 AND s.attempt=(SELECT MAX(attempt) FROM sessions WHERE slot_id=r.id)
               ORDER BY r.created_at, r.id""", (self.experiment_id,))
        done = []
        for row in rows:
            call = self._last_call(row["session_id"])
            if (call and call["status"] in INTERRUPTED_CALL_STATES and call["http_status"] != 429
                    and row["attempt"] < MAX_RATE_LIMITED_ATTEMPTS):
                self.database.mark_slot_retry_pending(row["slot_id"])
                done.append(dict(row, last_call_status=call["status"]))
        if done:
            atomic_json(self.trusted / f"requeued-interrupted-{utc_now().replace(':', '')}.json",
                        {"experiment_id": self.experiment_id, "recorded_at": utc_now(),
                         "reason": "the provider's answer stream or connection broke off and the session stopped; "
                                   "it is not the model's finished work",
                         "slots": done})
        return done

    def pack_finished(self) -> list[dict[str, Any]]:
        """Pack every finished session of this experiment that is not packed yet."""
        if not self.config.get("pack_finished_sessions"):
            return []
        done = []
        rows = self.database.query(
            """SELECT s.id FROM sessions s JOIN run_slots r ON r.id=s.slot_id
               WHERE r.experiment_id=? AND s.state!='running' ORDER BY s.started_at""", (self.experiment_id,))
        packed = self.settings.data_dir / "artifacts" / "experiments" / self.experiment_id / "packed"
        for row in rows:
            if (packed / f"{row['id']}.json").exists():
                continue
            record = pack_session(self.settings.data_dir, self.experiment_id, row["id"], self.runtime)
            if record is not None:
                print(json.dumps({"packed": record}, sort_keys=True), flush=True)
                done.append(record)
        return done

    def run_slot(self, slot: dict[str, Any]) -> dict[str, Any]:
        token = secrets.token_urlsafe(48)
        session = self.database.start_session(slot["id"], token_hash=sha256_bytes(token.encode("utf-8")),
                                              metadata={"harness": "featurebench-official",
                                                        "featurebench_version": FEATUREBENCH_VERSION})
        session_id, instance = session["id"], slot["task_id"]
        artifacts = SessionArtifacts(self.settings.data_dir / "artifacts", self.experiment_id, session_id, 0)
        redactor = Redactor([token])
        work = self.runtime / "sessions" / session_id
        work.mkdir(parents=True)
        (work / "config.toml").write_text(infer_config_toml(self.config["codex_version"]), encoding="utf-8")
        env = {**os.environ, "UHARNESS_INTERNAL_TOKEN": token, "UHARNESS_SESSION_ID": session_id,
               "UHARNESS_FB_CODEX_TEMPLATE": str(TEMPLATE), "UHARNESS_FB_MODEL_CATALOG": str(CATALOG),
               "UHARNESS_FB_GATEWAY_PORT": str(self.port), "UHARNESS_FB_CODEX_VERSION": self.config["codex_version"],
               "PYTHONPATH": str(ROOT / "src")}
        if self.config.get("apt_mirror"):
            env["UHARNESS_FB_APT_MIRROR"] = self.config["apt_mirror"]
        timeout = int(self.config.get("session_timeout_seconds", 3600))
        command = [sys.executable, "-m", "uharness.featurebench.infer_entry", "--agent", "codex",
                   "--model", self.config["model"], "--base-url", f"http://127.0.0.1:{self.port}/v1",
                   "--api-key", "unused-the-gateway-uses-the-session-token", "--version", self.config["codex_version"],
                   "--dataset", DATASET_REPOSITORY, "--data-version", DATASET_REVISION, "--split", DATASET_SPLIT,
                   "--task-id", instance, "--n-attempts", "1", "--n-concurrent", "1",
                   # FeatureBench 0.3.0 turns an absent --force-rerun into [] and then rejects
                   # it ("force_rerun_ids must be a non-empty list"). Each session has a fresh
                   # output directory, so forcing this one task changes nothing else.
                   "--force-rerun", instance,
                   "--output-dir", str(work / "infer"), "--timeout", str(timeout)]
        artifacts.write_json("featurebench-command.json", {"command": command[1:], "featurebench_version": FEATUREBENCH_VERSION,
                                                           "apt_mirror": self.config.get("apt_mirror")})
        started = time.monotonic()
        with (work / "infer-stdout.log").open("wb") as out, (work / "infer-stderr.log").open("wb") as err:
            process = subprocess.run(command, env=env, cwd=work, stdout=out, stderr=err, timeout=timeout + 1800)
        duration_ms = int((time.monotonic() - started) * 1000)
        outputs = list((work / "infer").glob("*/output.jsonl"))
        result = None
        if len(outputs) == 1:
            lines = [json.loads(line) for line in outputs[0].read_text(encoding="utf-8").splitlines() if line.strip()]
            result = lines[-1] if lines else None
        for path in sorted(work.rglob("*")):
            if path.is_file() and path.suffix in {".log", ".jsonl", ".json", ".diff", ".txt"} and path.stat().st_size < 64 * 1024 * 1024:
                artifacts.write_text(f"featurebench/{path.relative_to(work).as_posix()}",
                                     redactor.text(path.read_text(encoding="utf-8", errors="replace")))
            elif path.is_file() and path.name == "codex-home.tgz":
                artifacts.write_bytes(f"featurebench/{path.relative_to(work).as_posix()}", path.read_bytes(), "application/gzip")
        calls = self.database.query(
            """SELECT m.status,m.finish_reason,m.usage_status FROM model_calls m
               JOIN requests r ON r.id=m.request_id WHERE r.session_id=? ORDER BY r.sequence""", (session_id,))
        reason = termination(result, calls[-1] if calls else {})
        telemetry_failed = self.database.session(session_id)["telemetry_status"] == "failed"
        patch = (result or {}).get("model_patch") or ""
        details = {"fb_infer_return_code": process.returncode, "fb_success": (result or {}).get("success"),
                   "fb_error": redactor.text(str((result or {}).get("error") or ""))[:2000],
                   "model_calls": len(calls), "patch_sha256": sha256_bytes(patch.encode("utf-8")) if patch else None}
        if telemetry_failed:
            state, reason = "telemetry_failed", "telemetry_persistence_failure"
        else:
            state = "completed" if patch.strip() else "failed"
        artifacts.write_json("metadata.json", {**details, "state": state, "termination": reason})
        self.database.finish_session(session_id, state, reason, "incomplete" if telemetry_failed else "complete",
                                     duration_ms=duration_ms,
                                     slot_state="completed" if reason == "solution_missing" else None, metadata=details)
        evaluation = None
        if state == "completed" and (result or {}).get("success") is False:
            # Official fb eval skips predictions whose infer run failed, so they are not resolved.
            self.database.record_evaluation(
                session_id, 0, f"featurebench-{FEATUREBENCH_VERSION}", sha256_bytes(patch.encode("utf-8")), "fail",
                {"report": None, "skipped_by_official_eval": "infer success=false"}, None)
            evaluation = {"outcome": "fail", "infrastructure_error": None}
        elif state == "completed":
            evaluation = self.evaluate(session_id, instance, outputs[0], patch, artifacts)
        artifacts.finalize({"session_id": session_id, "state": state, "termination": reason, **details,
                            "evaluation": evaluation})
        return {"session_id": session_id, "state": state, "termination": reason, "evaluation": evaluation}

    def evaluate(self, session_id: str, instance: str, predictions: Path, patch: str,
                 artifacts: SessionArtifacts) -> dict[str, Any]:
        subprocess.run([str(fb_binary()), "eval", "-p", str(predictions), "--dataset", DATASET_REPOSITORY,
                        "--data-version", DATASET_REVISION, "--split", DATASET_SPLIT, "--task-id", instance,
                        "--n-concurrent", "1"], cwd=predictions.parent, check=False)
        reports = list((predictions.parent / "eval_outputs" / instance).glob("attempt-*/report.json"))
        if len(reports) == 1:
            report = json.loads(reports[0].read_text(encoding="utf-8"))
            outcome, error = report_outcome(report, instance)
            for path in sorted(reports[0].parent.iterdir()):
                if path.is_file() and path.stat().st_size < 64 * 1024 * 1024:
                    artifacts.write_text(f"evaluation/{path.name}", path.read_text(encoding="utf-8", errors="replace"))
        else:
            report, outcome, error = {}, "not_evaluated", f"{len(reports)} evaluation reports"
        self.database.record_evaluation(
            session_id, 0, f"featurebench-{FEATUREBENCH_VERSION}", sha256_bytes(patch.encode("utf-8")), outcome,
            {"report": report, "known_reference_failure": instance in self.config.get("known_reference_failures", {})},
            "evaluation/report.json" if len(reports) == 1 else None, infrastructure_error=error)
        return {"outcome": outcome, "infrastructure_error": error}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m uharness.featurebench")
    parser.add_argument("command", choices=["validate", "prepare", "run", "status", "pack", "unpack",
                                                   "requeue-rate-limited", "requeue-interrupted"])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--session", help="unpack: the session to restore")
    args = parser.parse_args(argv)
    config = load_config(args.config)
    settings = Settings.from_env()
    campaign = Campaign(settings, config)
    if args.command == "status":
        output: Any = campaign.database.experiment_summary(campaign.experiment_id)
    elif args.command == "pack":
        output = campaign.pack_finished()
    elif args.command == "requeue-rate-limited":
        output = campaign.requeue_rate_limited()
    elif args.command == "requeue-interrupted":
        output = campaign.requeue_interrupted()
    elif args.command == "unpack":
        if not args.session:
            parser.error("unpack needs --session")
        output = unpack_session(settings.data_dir, campaign.experiment_id, args.session)
    else:
        if args.command == "run":
            output = campaign.run()
        else:
            rows = select_rows(load_rows(), config)
            output = campaign.validate(rows) if args.command == "validate" else {"configuration_hash": campaign.prepare(rows)}
    print(json.dumps(output, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
