"""Trusted orchestrator for isolated Docker sessions and explicit attempt lineage."""

from __future__ import annotations

import json
import os
import secrets
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .config import Settings, read_secret_file
from .security import Redactor
from .storage.artifacts import SessionArtifacts
from .storage.database import Database
from .util import new_id, sha256_bytes, sha256_file, utc_now
from .resources import ResourceSampler


CODEX_SANDBOX_MODE = "danger-full-access"


@dataclass(frozen=True)
class RunnerEnvironment:
    provider_key: str
    validated_model_catalog: Path
    reasoning_effort: str = "max"
    docker_network: str = "uharness-agent-internal"
    agent_image: str = "uharness-agent:0.1.0"
    gateway_url: str = "http://gateway:8080/v1"
    session_timeout_seconds: int = 3600


class SessionRunner:
    def __init__(self, settings: Settings, database: Database, repo_root: Path) -> None:
        self.settings = settings
        self.database = database
        self.repo_root = repo_root
        self._artifact_lock = threading.Lock()

    def _codex_home(self, root: Path, token: str, environment: RunnerEnvironment) -> dict[str, str]:
        template = (self.repo_root / "configs" / "codex" / "config.toml.template").read_text(encoding="utf-8")
        if "__UHARNESS_SESSION_TOKEN__" not in template and "env_key" not in template:
            raise RuntimeError("invalid Codex configuration template")
        config = template.replace("http://gateway:8080/v1", environment.gateway_url)
        config = config.replace("__UHARNESS_CODEX_SANDBOX_MODE__", CODEX_SANDBOX_MODE)
        (root / "config.toml").write_text(config, encoding="utf-8")
        model_catalog = environment.validated_model_catalog
        if not model_catalog.is_file() or model_catalog.is_symlink():
            raise RuntimeError("validated model catalog is required")
        (root / "models.json").write_bytes(model_catalog.read_bytes())
        return {
            "config": "codex-config.toml",
            "model_catalog": "models.json",
            "gateway_base_url": environment.gateway_url,
            "internal_token_sha256": sha256_bytes(token.encode("utf-8")),
        }

    def _agent_command(
        self, workspace: Path, codex_home: Path, environment: RunnerEnvironment, job_name: str
    ) -> list[str]:
        return [
            "docker", "run", "-i", "--rm", "--init", "--name", job_name,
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
        session = self.database.start_session(slot["id"], retry_of=retry_of, token_hash=token_hash)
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
        artifacts.write_json("metadata.json", metadata)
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
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        if process.stdin is not None:
            process.stdin.write(prompt.encode("utf-8"))
            process.stdin.flush()
            process.stdin.close()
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
        try:
            return_code = process.wait(timeout=environment.session_timeout_seconds)
        except subprocess.TimeoutExpired:
            process.kill()
            return_code = -signal.SIGKILL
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
        if telemetry_failed:
            state, termination = "telemetry_failed", "telemetry_persistence_failure"
        elif return_code != 0 and solution_bytes is None:
            state, termination = "failed", "codex_exit_nonzero"
        elif solution_bytes is None:
            state, termination = "failed", "solution_missing"
        else:
            state, termination = "completed", "codex_exit"
        self.database.finish_session(
            session_id, state, termination, "incomplete" if telemetry_failed else "complete", duration_ms=duration_ms,
            slot_state="completed" if termination == "solution_missing" else None,
        )
        summary = {
            "session_id": session_id,
            "state": state,
            "termination": termination,
            "duration_ms": duration_ms,
            "codex_return_code": return_code,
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
