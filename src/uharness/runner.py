"""Trusted orchestrator for isolated Docker sessions and explicit attempt lineage."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import BASELINE_MODEL, REASONING_EFFORT, Settings
from .security import Redactor
from .storage.artifacts import SessionArtifacts
from .storage.database import Database
from .util import new_id, sha256_bytes, utc_now
from .resources import ResourceSampler


CODEX_SANDBOX_MODE = "danger-full-access"
AGENT_IMAGE = "uharness-agent:0.1.0-py310.16-16993a3"


def render_config(root: Path) -> str:
    template = (root / "configs/codex/config.toml.template").read_text(encoding="utf-8")
    if 'web_search = "disabled"' not in template.split("[model_providers.")[0].splitlines():
        raise RuntimeError("search must be disabled")
    template = template.replace('model = "glm-5.3-flash"', f'model = "{BASELINE_MODEL}"', 1)
    template = template.replace('model_reasoning_effort = "max"', f'model_reasoning_effort = "{REASONING_EFFORT}"', 1)
    return template.replace("__UHARNESS_CODEX_SANDBOX_MODE__", CODEX_SANDBOX_MODE)


def termination_reason(code: int, timed_out: bool, has_file: bool, last: dict[str, Any]) -> str:
    if timed_out:
        return "session_timeout"
    if code != 0:
        if last.get("finish_reason") == "max_output_tokens":
            return "output_budget_exhausted"
        if last.get("status") in {"stream_interrupted", "provider_error", "transport_error",
                                  "client_disconnected", "response_failed", "response_incomplete"}:
            return last["status"]
        return "codex_exit_nonzero"
    return "codex_exit" if has_file else "solution_missing"


@dataclass(frozen=True)
class RunnerEnvironment:
    provider_key: str
    validated_model_catalog: Path
    plan: dict[str, Any]
    reasoning_effort: str = REASONING_EFFORT
    docker_network: str = "uharness-qwen-agent-internal"
    agent_image: str = AGENT_IMAGE
    gateway_url: str = "http://gateway:8080/v1"
    session_timeout_seconds: int = 3600


class SessionRunner:
    def __init__(self, settings: Settings, database: Database, repo_root: Path) -> None:
        self.settings = settings
        self.database = database
        self.repo_root = repo_root
        self._artifact_lock = threading.Lock()

    def _codex_home(self, root: Path, token: str, environment: RunnerEnvironment) -> dict[str, str]:
        config = render_config(self.repo_root)
        if config != environment.plan["codex_config"]:
            raise RuntimeError("effective Codex configuration changed")
        (root / "config.toml").write_text(config, encoding="utf-8")
        model_catalog = environment.validated_model_catalog
        if not model_catalog.is_file() or model_catalog.is_symlink():
            raise RuntimeError("validated model catalog is required")
        catalog = model_catalog.read_bytes()
        if sha256_bytes(catalog) != environment.plan["model_catalog_sha256"]:
            raise RuntimeError("model catalog changed")
        (root / "models.json").write_bytes(catalog)
        return {
            "config": "codex-config.toml",
            "model_catalog": "model-catalog.json",
            "gateway_base_url": environment.gateway_url,
            "internal_token_sha256": sha256_bytes(token.encode("utf-8")),
        }

    def _agent_command(
        self, workspace: Path, codex_home: Path, environment: RunnerEnvironment, job_name: str
    ) -> list[str]:
        return [
            "docker", "run", "--pull=never", "-i", "--rm", "--init", "--name", job_name,
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--network", environment.docker_network,
            "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "512", "--memory", "3g", "--cpus", "1.5",
            "--tmpfs", "/tmp:rw,size=512m",
            "--volume", f"{workspace.resolve()}:/workspace:rw",
            "--volume", f"{codex_home.resolve()}:/home/codex:rw",
            "--env", "CODEX_HOME=/home/codex",
            "--env", "UHARNESS_INTERNAL_TOKEN",
            "--env", "UHARNESS_SESSION_ID",
            "--workdir", "/workspace",
            environment.agent_image,
            "codex", "exec", "--json", "--skip-git-repo-check",
            "-c", 'web_search="disabled"',
            "--sandbox", CODEX_SANDBOX_MODE, "-o", "/home/codex/final-message.txt", "-",
        ]

    def run_session(
        self,
        experiment_id: str,
        slot: dict[str, Any],
        task: dict[str, Any],
        *,
        retry_of: str | None = None,
        environment: RunnerEnvironment,
    ) -> dict[str, Any]:
        if os.getuid() == 0:
            raise RuntimeError("run the orchestrator as a non-root user so the agent is not started as root")
        token = secrets.token_urlsafe(48)
        token_hash = sha256_bytes(token.encode("utf-8"))
        identity = {"runtime": environment.plan["runtime"], "configuration_hash": slot["configuration_hash"]}
        session = self.database.start_session(slot["id"], retry_of=retry_of, token_hash=token_hash, metadata=identity)
        session_id = session["id"]
        artifacts = SessionArtifacts(self.settings.data_dir / "artifacts", experiment_id, session_id, 0)
        runtime_root = self.settings.data_dir / "runtime" / "sessions" / session_id
        workspace = runtime_root / "workspace"
        codex_home = runtime_root / "codex-home"
        workspace.mkdir(parents=True, exist_ok=True)
        codex_home.mkdir(parents=True, exist_ok=True)
        redactor = Redactor([token, environment.provider_key])
        started_monotonic = time.monotonic()
        config_snapshot = self._codex_home(codex_home, token, environment)
        prompt = task["prompt"]
        (workspace / "TASK.md").write_text(prompt, encoding="utf-8")
        metadata = {
            **identity,
            "session_id": session_id,
            "experiment_id": experiment_id,
            "task_id": task["id"],
            "attempt": session["attempt"],
            "retry_of": retry_of,
            "codex_version": self.settings.codex_version,
            "codex_npm_integrity": self.settings.codex_npm_integrity,
            "codex_sandbox_mode": CODEX_SANDBOX_MODE,
            "mode": self.settings.mode,
            "model": self.settings.model,
            "provider_base_url": self.settings.provider_base_url,
            "reasoning_effort": environment.reasoning_effort,
            "reasoning_summary": "none",
            "provider_request_retries": 0,
            "provider_stream_retries": 0,
            "additional_compression": False,
            "local_slm": False,
            "intelligent_routing": False,
            "config": config_snapshot,
            "workspace": "runtime-only; never published",
        }
        artifacts.write_json("config.json", environment.plan)
        artifacts.write_text("codex-config.toml", redactor.text(environment.plan["codex_config"]))
        artifacts.write_text("model-catalog.json", redactor.text((codex_home / "models.json").read_text()))
        artifacts.write_bytes("prompt.txt", prompt.encode("utf-8"), "text/plain")
        command = self._agent_command(workspace, codex_home, environment, f"uharness-{session_id}")
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": "/home/codex",
            "TERM": "dumb",
            "CODEX_HOME": "/home/codex",
            "UHARNESS_INTERNAL_TOKEN": token,
            "UHARNESS_SESSION_ID": session_id,
        }
        try:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, env=env)
        except OSError as error:
            failure = {"session_id": session_id, "state": "failed", "termination": "process_start_failed",
                       "codex_return_code": None, "error_type": type(error).__name__, "solution_sha256": None}
            self.database.finish_session(session_id, "failed", "process_start_failed", metadata={**identity, **failure})
            artifacts.write_json("metadata.json", {**metadata, **failure})
            artifacts.finalize(failure)
            raise
        if process.stdin is not None:
            try:
                with process.stdin:
                    process.stdin.write(prompt.encode("utf-8"))
            except BrokenPipeError:
                self.database.record_gap(session_id, "stdin_closed", "process exited before reading prompt")
        sampler = ResourceSampler(self.database, artifacts, runtime_root, session_id=session_id, process_id=process.pid)
        sampler.start()
        stdout_lines: list[str] = []

        def reader() -> None:
            assert process.stdout is not None
            for raw in process.stdout:
                line = raw.decode("utf-8", errors="replace")
                stdout_lines.append(line)
                with self._artifact_lock:
                    artifacts.append_text("stdout.log", redactor.text(line))
                    payload: Any
                    try:
                        payload = json.loads(line)
                    except json.JSONDecodeError:
                        payload = {"type": "stdout.raw", "data": line}
                    artifacts.append("events", {
                        "event_id": new_id("event"),
                        "timestamp": utc_now(),
                        "source_id": self.settings.source_id,
                        "session_id": session_id,
                        "type": str(payload.get("type", "stdout.raw")) if isinstance(payload, dict) else "stdout.raw",
                        "payload": redactor.value(payload),
                    })

        error_lines: list[str] = []

        def error_reader() -> None:
            assert process.stderr is not None
            for raw in process.stderr:
                line = raw.decode("utf-8", errors="replace")
                error_lines.append(line)
                with self._artifact_lock:
                    artifacts.append_text("stderr.log", redactor.text(line))

        threads = [threading.Thread(target=reader), threading.Thread(target=error_reader)]
        for thread in threads:
            thread.start()
        timed_out = False
        try:
            return_code = process.wait(timeout=environment.session_timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            process.kill()
            return_code = process.wait()
            subprocess.run(["docker", "kill", f"uharness-{session_id}"], capture_output=True)
            error_lines.append("process.timeout\n")
        for thread in threads:
            thread.join()
        resource_summary = sampler.stop()
        for thread in threads:
            if thread.is_alive():
                self.database.record_gap(session_id, "output_reader_not_stopped", "output reader thread hung")

        history_files: list[str] = []
        binary_skipped = 0
        for path in sorted(codex_home.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            relative = path.relative_to(codex_home).as_posix()
            if path.suffix in {".jsonl", ".json", ".toml", ".log", ".txt"} and path.stat().st_size < 32 * 1024 * 1024:
                text = path.read_text(encoding="utf-8", errors="replace")
                target = Path("codex-home") / relative
                with self._artifact_lock:
                    artifacts.write_text(target.as_posix(), redactor.text(text))
                history_files.append(target.as_posix())
            else:
                binary_skipped += 1
        if binary_skipped:
            self.database.record_gap(
                session_id, "unsupported_codex_home_binary",
                f"{binary_skipped} binary or oversized files were retained on the trusted host but not published",
            )

        solution_bytes: bytes | None = None
        solution_path = workspace / "solution.py"
        if solution_path.is_symlink() or not solution_path.is_file():
            if solution_path.exists() or solution_path.is_symlink():
                self.database.record_gap(session_id, "unsafe_solution_path", "solution path is not a regular file")
        else:
            data = solution_path.read_bytes()
            if len(data) > 1024 * 1024:
                self.database.record_gap(session_id, "solution_too_large", f"{len(data)} bytes")
            else:
                solution_bytes = data
                artifacts.write_bytes("solution.py", data, "text/x-python")

        duration_ms = int((time.monotonic() - started_monotonic) * 1000)
        telemetry_failed = self.database.session(session_id)["telemetry_status"] == "failed"
        calls = self.database.query(
            """SELECT m.id,m.status,m.finish_reason,m.usage_status FROM model_calls m
               JOIN requests r ON r.id=m.request_id WHERE r.session_id=? ORDER BY r.sequence""", (session_id,))
        last = calls[-1] if calls else {}
        details = {
            **identity, "codex_return_code": return_code, "session_timeout": timed_out,
            "last_call": last, "incomplete_usage_calls": [c["id"] for c in calls if c["usage_status"] != "complete"],
        }
        if telemetry_failed:
            state, termination = "telemetry_failed", "telemetry_persistence_failure"
        else:
            termination = termination_reason(return_code, timed_out, solution_bytes is not None, last)
            state = "completed" if solution_bytes is not None else "failed"
        artifacts.write_json("metadata.json", {**metadata, **details, "state": state, "termination": termination})
        self.database.finish_session(
            session_id, state, termination, "incomplete" if telemetry_failed else "complete", duration_ms=duration_ms,
            slot_state="completed" if termination == "solution_missing" else None,
            metadata=details,
        )
        summary = {
            "session_id": session_id,
            "state": state,
            "termination": termination,
            "duration_ms": duration_ms,
            **details,
            "solution_sha256": sha256_bytes(solution_bytes) if solution_bytes is not None else None,
            "repair_rounds": self.database.repair_rounds(session_id),
            "resources": resource_summary,
            "codex_history_files": sorted(history_files),
            "redaction_applied": redactor.count > 0,
        }
        if binary_skipped:
            summary["unpublished_binary_history_files"] = binary_skipped
        with self._artifact_lock:
            artifacts.finalize(summary)
        return {"session_id": session_id, "state": state, "termination": termination, **summary}
