"""Z.ai baseline policy and official endpoint validation."""

from __future__ import annotations

from dataclasses import dataclass

from ..config import BASELINE_MODEL, OFFICIAL_ZAI_RESPONSES_BASE_URL


@dataclass(frozen=True)
class ProviderFacts:
    endpoint: str = OFFICIAL_ZAI_RESPONSES_BASE_URL
    wire_api: str = "responses"
    model: str = BASELINE_MODEL
    coding_plan_permission_verified: bool = False
    live_streaming_verified: bool = False
    live_tools_verified: bool = False
    live_usage_verified: bool = False


def responses_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/responses"


def validate_experimental_gate(facts: ProviderFacts) -> None:
    """Block paid campaigns until every provider acceptance gate has evidence."""
    missing = [
        name
        for name in (
            "coding_plan_permission_verified",
            "live_streaming_verified",
            "live_tools_verified",
            "live_usage_verified",
        )
        if not getattr(facts, name)
    ]
    if missing:
        raise RuntimeError(f"provider validation gates are incomplete: {', '.join(missing)}")
