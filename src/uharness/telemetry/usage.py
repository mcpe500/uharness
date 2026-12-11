"""Authoritative provider token accounting for OpenAI Responses usage."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable


@dataclass(frozen=True)
class NormalizedUsage:
    status: str
    input_tokens: int | None
    output_tokens: int | None
    cached_input_tokens: int | None
    reasoning_output_tokens: int | None
    provider_total_tokens: int | None
    raw_usage: dict[str, Any] | None

    @property
    def reasoner_tokens(self) -> int | None:
        if self.status != "complete":
            return None
        # Cached input and reasoning output are subsets of the provider totals.
        return self.input_tokens + self.output_tokens  # type: ignore[operator]


def _integer(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"usage token count must be a non-negative integer: {value!r}")
    return value


def normalize_usage(raw: Any) -> NormalizedUsage:
    """Preserve raw usage and normalize Responses or compatible field names.

    Missing usage is not zero. Partial usage contributes only to known subtotals;
    an experiment containing it has an incomplete (null) grand total.
    """
    if raw is None:
        return NormalizedUsage("missing", None, None, None, None, None, None)
    if not isinstance(raw, dict):
        raise ValueError("provider usage must be an object")

    input_value = raw.get("input_tokens", raw.get("prompt_tokens"))
    output_value = raw.get("output_tokens", raw.get("completion_tokens"))
    input_details = raw.get("input_tokens_details") or raw.get("prompt_tokens_details") or {}
    output_details = raw.get("output_tokens_details") or raw.get("completion_tokens_details") or {}
    cached_value = input_details.get("cached_tokens", raw.get("cached_input_tokens"))
    reasoning_value = output_details.get("reasoning_tokens", raw.get("reasoning_output_tokens"))

    input_tokens = _integer(input_value)
    output_tokens = _integer(output_value)
    cached = _integer(cached_value)
    reasoning = _integer(reasoning_value)
    provider_total = _integer(raw.get("total_tokens"))
    if input_tokens is None and output_tokens is None:
        status = "missing"
    elif input_tokens is None or output_tokens is None:
        status = "partial"
    else:
        status = "complete"
    return NormalizedUsage(
        status=status,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached,
        reasoning_output_tokens=reasoning,
        provider_total_tokens=provider_total,
        raw_usage=raw,
    )


@dataclass(frozen=True)
class TokenTotals:
    known_input_tokens: int
    known_output_tokens: int
    known_cached_input_tokens: int
    known_reasoning_output_tokens: int
    known_reasoner_subtotal: int
    reasoner_tokens_total: int | None
    incomplete_call_ids: tuple[str, ...]


def summarize_token_usage(calls: Iterable[tuple[str, Any]]) -> TokenTotals:
    """Summarize actual model invocations, never transport attempts or duplicates."""
    normalized = [(call_id, usage if isinstance(usage, NormalizedUsage) else normalize_usage(usage)) for call_id, usage in calls]
    known_input = sum(item.input_tokens or 0 for _, item in normalized)
    known_output = sum(item.output_tokens or 0 for _, item in normalized)
    known_cached = sum(item.cached_input_tokens or 0 for _, item in normalized)
    known_reasoning = sum(item.reasoning_output_tokens or 0 for _, item in normalized)
    incomplete = tuple(call_id for call_id, item in normalized if item.status != "complete")
    known_subtotal = known_input + known_output
    return TokenTotals(
        known_input_tokens=known_input,
        known_output_tokens=known_output,
        known_cached_input_tokens=known_cached,
        known_reasoning_output_tokens=known_reasoning,
        known_reasoner_subtotal=known_subtotal,
        reasoner_tokens_total=None if incomplete else known_subtotal,
        incomplete_call_ids=incomplete,
    )
