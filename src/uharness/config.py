"""Validated, non-secret application configuration."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from . import PROTOCOL_VERSION

# This branch runs a second cloud model beside the baseline. Endpoint, model and effort come
# from the untracked .env, so a private endpoint address never enters the repository.
OFFICIAL_ZAI_RESPONSES_BASE_URL = os.environ.get("CLOUD_BASE_URL", "https://api.z.ai/api/v1").rstrip("/")
BASELINE_MODEL = os.environ.get("CLOUD_MODEL", "glm-5.3-flash")
REASONING_EFFORT = os.environ.get("CLOUD_REASONING_EFFORT", "max")
SUPPORTED_PHASES = {"development", "smoke", "pilot", "exploratory", "main"}
SUPPORTED_MODES = {"baseline"}


class ConfigurationError(ValueError):
    pass


def _boolean(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigurationError(f"invalid boolean: {value!r}")


def read_secret_file(path: Path) -> str:
    """Read a secret only from a non-symlinked owner-only regular file."""
    file_stat = path.lstat()
    if not stat.S_ISREG(file_stat.st_mode) or path.is_symlink():
        raise ConfigurationError(f"secret must be a regular non-symlinked file: {path}")
    if stat.S_IMODE(file_stat.st_mode) & 0o077:
        raise ConfigurationError(f"secret file permissions must be 0600: {path}")
    value = path.read_text(encoding="utf-8").strip()
    if not value:
        raise ConfigurationError(f"secret file is empty: {path}")
    return value


@dataclass(frozen=True)
class Settings:
    source_id: str = "vps-01"
    data_dir: Path = Path("./data")
    export_dir: Path = Path("./export")
    mode: str = "baseline"
    provider: str = "zai"
    provider_base_url: str = OFFICIAL_ZAI_RESPONSES_BASE_URL
    model: str = BASELINE_MODEL
    concurrency: int = 1
    telemetry_level: str = "full"
    telemetry_failure_policy: str = "stop"
    min_free_disk_gib: float = 5.0
    export_include_active: bool = False
    request_timeout_seconds: float = 300.0
    max_request_bytes: int = 16 * 1024 * 1024
    codex_version: str = "0.175.0"
    codex_npm_integrity: str = "sha512-sKjmKQxqx9+m5pQGuh1jfEQpr9J2e5mDd12tIeppLpQmNMVOeNBaX/fjUxzMEw5IXtIBod/HMCQxezB2nNn7pw=="
    bigcodebench_version: str = "0.2.5"
    dataset_revision: str = "298d2cc7b96612e15e47313c3603ee124cee0c1f"
    dataset_split: str = "v0.1.4"
    protocol_version: str = PROTOCOL_VERSION

    def __post_init__(self) -> None:
        if self.mode not in SUPPORTED_MODES:
            raise ConfigurationError(
                f"mode {self.mode!r} is not implemented; v0.1.0 supports only 'baseline'"
            )
        if self.provider not in {"zai", "qwen"}:
            raise ConfigurationError("provider must be 'zai' or 'qwen'")
        if self.model != BASELINE_MODEL:
            raise ConfigurationError(f"baseline model must remain {BASELINE_MODEL!r}")
        if self.telemetry_level != "full":
            raise ConfigurationError("v0.1.0 requires full telemetry")
        if self.telemetry_failure_policy != "stop":
            raise ConfigurationError("telemetry failure policy must be 'stop'")
        if self.concurrency < 1:
            raise ConfigurationError("concurrency must be at least one")
        if self.min_free_disk_gib < 0:
            raise ConfigurationError("minimum free disk cannot be negative")
        if self.max_request_bytes < 1024:
            raise ConfigurationError("maximum request size is unreasonably small")
        if not self.source_id or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in self.source_id):
            raise ConfigurationError("source_id may contain only letters, numbers, '_' and '-'")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if environ is None else environ
        return cls(
            source_id=env.get("NODE_ID", "vps-01"),
            data_dir=Path(env.get("HOST_DATA_DIR", "./data")).expanduser(),
            export_dir=Path(env.get("HOST_EXPORT_DIR", "./export")).expanduser(),
            mode=env.get("HARNESS_MODE", "baseline"),
            provider=env.get("CLOUD_PROVIDER", "zai"),
            provider_base_url=env.get("CLOUD_BASE_URL", OFFICIAL_ZAI_RESPONSES_BASE_URL).rstrip("/"),
            model=env.get("CLOUD_MODEL", BASELINE_MODEL),
            concurrency=int(env.get("BENCHMARK_CONCURRENCY", "1")),
            telemetry_level=env.get("TELEMETRY_LEVEL", "full"),
            telemetry_failure_policy=env.get("TELEMETRY_FAILURE_POLICY", "stop"),
            min_free_disk_gib=float(env.get("MIN_FREE_DISK_GIB", "5")),
            export_include_active=_boolean(env.get("EXPORT_INCLUDE_ACTIVE", "false")),
            request_timeout_seconds=float(env.get("PROVIDER_TIMEOUT_SECONDS", "300")),
            max_request_bytes=int(env.get("MAX_REQUEST_BYTES", str(16 * 1024 * 1024))),
            codex_version=env.get("CODEX_VERSION", "0.175.0"),
            bigcodebench_version=env.get("BIGCODEBENCH_VERSION", "0.2.5"),
            dataset_revision=env.get("BIGCODEBENCH_DATASET_REVISION", "298d2cc7b96612e15e47313c3603ee124cee0c1f"),
            dataset_split=env.get("BIGCODEBENCH_DATASET_SPLIT", "v0.1.4"),
        )

    def validate_official_provider(self) -> None:
        if self.provider_base_url != OFFICIAL_ZAI_RESPONSES_BASE_URL:
            raise ConfigurationError(
                f"experimental provider endpoint changed; expected {OFFICIAL_ZAI_RESPONSES_BASE_URL}"
            )
