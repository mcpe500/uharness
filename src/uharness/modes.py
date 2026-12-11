"""Explicit treatment-mode registry; only transparent baseline exists in v0.1.0."""

from __future__ import annotations

FUTURE_MODES = {"u_harness", "code_selection", "staged_planning"}


def validate_mode(mode: str) -> str:
    if mode == "baseline":
        return mode
    if mode in FUTURE_MODES:
        raise NotImplementedError(f"treatment mode {mode!r} is reserved for a future milestone")
    raise ValueError(f"unknown harness mode: {mode!r}")
