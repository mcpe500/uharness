"""Bounded resource sampling with documented peak definitions."""

from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from .storage.artifacts import SessionArtifacts
from .storage.database import Database
from .util import utc_now


class ResourceSampler(threading.Thread):
    def __init__(
        self,
        database: Database,
        artifacts: SessionArtifacts,
        scan_path: Path,
        *,
        session_id: str,
        process_id: int,
        interval_ms: int = 1000,
    ) -> None:
        super().__init__(name=f"resource-sampler-{process_id}", daemon=True)
        self.database = database
        self.artifacts = artifacts
        self.scan_path = scan_path
        self.session_id = session_id
        self.process_id = process_id
        self.interval_ms = max(100, interval_ms)
        self._stop_event = threading.Event()
        self._previous_cpu_ticks: float | None = None
        self._previous_time: float | None = None
        self.peak_rss_bytes = 0
        self.peak_cpu_percent = 0.0
        self.samples = 0

    def _cpu_ticks(self) -> float:
        fields = Path(f"/proc/{self.process_id}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
        utime, stime = float(fields[11]), float(fields[12])
        return utime + stime

    def _rss_bytes(self) -> int:
        status = Path(f"/proc/{self.process_id}/status").read_text(encoding="utf-8")
        for line in status.splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
        return 0

    def run(self) -> None:
        clock_ticks = float(os.sysconf("SC_CLK_TCK"))
        monotonic_start = time.monotonic()
        while not self._stop_event.wait(self.interval_ms / 1000):
            try:
                now = utc_now()
                monotonic = time.monotonic()
                cpu_ticks = self._cpu_ticks()
                rss = self._rss_bytes()
                cpu_percent = 0.0
                if self._previous_cpu_ticks is not None and self._previous_time is not None:
                    elapsed = monotonic - self._previous_time
                    if elapsed > 0:
                        cpu_percent = ((cpu_ticks - self._previous_cpu_ticks) / clock_ticks) / elapsed * 100.0
                self._previous_cpu_ticks = cpu_ticks
                self._previous_time = monotonic
                self.peak_rss_bytes = max(self.peak_rss_bytes, rss)
                self.peak_cpu_percent = max(self.peak_cpu_percent, cpu_percent)
                sample: dict[str, Any] = {
                    "timestamp": now,
                    "scope": "host_process",
                    "session_id": self.session_id,
                    "pid": self.process_id,
                    "container_id": None,
                    "cpu_percent": cpu_percent,
                    "ram_bytes": rss,
                    "vram_bytes": None,
                    "disk_bytes": shutil.disk_usage(self.scan_path).free,
                    "sampling_interval_ms": self.interval_ms,
                    "peak_definition": "process_resident_peak_over_samples",
                    "protocol_elapsed_ms": int((monotonic - monotonic_start) * 1000),
                }
                self.database.record_resource(self.session_id, sample)
                self.artifacts.append("resources", sample)
                self.samples += 1
            except (FileNotFoundError, ProcessLookupError):
                break
            except Exception:
                # A resource sampling failure is telemetry, not a benchmark failure.
                self.database.record_gap(None, "resource_sampling_failed", f"resource sampling stopped after {self.samples} samples")
                break

    def stop(self) -> dict[str, Any]:
        self._stop_event.set()
        self.join(timeout=5)
        summary = {
            "samples": self.samples,
            "peak_rss_bytes": self.peak_rss_bytes,
            "peak_cpu_percent": self.peak_cpu_percent,
            "interval_ms": self.interval_ms,
        }
        if self.is_alive():
            self.database.record_gap(None, "resource_sampler_not_stopped", "sampler thread did not stop")
        return summary