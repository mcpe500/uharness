"""Explicit, recorded live provider validation. Never called implicitly."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ...config import BASELINE_MODEL, OFFICIAL_ZAI_RESPONSES_BASE_URL
from ...telemetry.streaming import EventDeduplicator, SSEDecoder
from ...telemetry.usage import normalize_usage
from ...util import atomic_json, new_id, utc_now


@dataclass(frozen=True)
class ProviderGate:
    endpoint_verified: bool
    model_verified: bool
    streaming_verified: bool
    usage_verified: bool
    error: str | None = None

    def as_facts(self) -> Any:
        from .zai import ProviderFacts

        return ProviderFacts(
            endpoint=OFFICIAL_ZAI_RESPONSES_BASE_URL,
            model=BASELINE_MODEL if self.model_verified else "unknown",
            coding_plan_permission_verified=self.endpoint_verified and self.model_verified,
            live_streaming_verified=self.streaming_verified,
            live_tools_verified=False,
            live_usage_verified=self.usage_verified,
        )


def _headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}


def validate_live(base_url: str, api_key: str, record_path: Path) -> dict[str, Any]:
    """Perform one explicitly approved minimal non-stream and stream probe."""
    if base_url.rstrip("/") != OFFICIAL_ZAI_RESPONSES_BASE_URL:
        raise RuntimeError("live provider validation requires the official Responses endpoint")
    endpoint = f"{base_url.rstrip('/')}/responses"
    payload = {
        "model": BASELINE_MODEL,
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "ping"}]}],
        "stream": False,
    }
    endpoint_error: str | None = None
    usage_verified = False
    model_verified = False
    status = 0
    with httpx.Client(timeout=30.0) as client:
        try:
            response = client.post(endpoint, json=payload, headers=_headers(api_key))
            status = response.status_code
            body: dict[str, Any] | None = response.json() if status == 200 else None
            if status == 200 and isinstance(body, dict):
                model_verified = body.get("model") == BASELINE_MODEL
                usage_verified = normalize_usage(body.get("usage")).status == "complete"
            else:
                endpoint_error = f"HTTP {status}"
        except httpx.HTTPError as error:
            status = 0
            body = None
            endpoint_error = type(error).__name__
        stream_error: str | None = None
        streaming_verified = False
        stream_usage_verified = False
        try:
            with client.stream(
                "POST", f"{endpoint}", json={**payload, "stream": True}, headers={headers_accept_event_stream(api_key)}
            ) as stream:
                if stream.status_code != 200:
                    stream_error = f"HTTP {stream.status_code}"
                else:
                    decoder = SSEDecoder()
                    deduplicator = EventDeduplicator()
                    completed: dict[str, Any] | None = None
                    for chunk in stream.iter_bytes():
                        for event in decoder.feed(chunk):
                            payload_object = event.json_data()
                            if isinstance(payload_object, dict) and payload_object.get("type") == "response.completed":
                                identity = deduplicator.identity(event, payload_object)
                                if deduplicator.admit(identity, payload_object):
                                    response_object = payload_object.get("response")
                                    if not isinstance(response_object, dict):
                                        stream_error = "response.completed lacks response object"
                                    else:
                                        completed = response_object
                        if completed is not None:
                            break
                    for event in decoder.finish():
                        if completed is None:
                            payload_object = event.json_data()
                            if isinstance(payload_object, dict) and payload_object.get("type") == "response.completed":
                                completed = payload_object.get("response") if isinstance(payload_object.get("response"), dict) else None
                    if completed is None:
                        stream_error = stream_error or "response.completed not observed"
                    else:
                        streaming_verified = True
                        stream_usage_verified = normalize_usage(completed.get("usage")).status == "complete"
        except httpx.HTTPError as error:
            stream_error = type(error).__name__

    result = {
        "schema_version": "uharness.provider-gate.v1",
        "checked_at": utc_now(),
        "endpoint": OFFICIAL_ZAI_RESPONSES_BASE_URL,
        "probe_cost_recorded": False,
        "checks": {
            "endpoint_and_model": {"status": "passed" if (status == 200 and model_verified and not endpoint_error) else "failed", "error": endpoint_error, "http_status": status},
            "streaming": {"status": "passed" if streaming_verified else "failed", "error": stream_error},
            "nonstream_usage": {"status": "passed" if usage_verified else "failed"},
            "stream_usage": {"status": "passed" if stream_usage_verified else "failed"},
        },
    }
    gate = ProviderGate(
        endpoint_verified=not endpoint_error and model_verified,
        model_verified=model_verified,
        streaming_verified=streaming_verified,
        usage_verified=usage_verified and stream_usage_verified,
    )
    if not all(check["status"] == "passed" for check in result["checks"].values()):
        result["blocker"] = "live provider gate failed; paid campaigns remain blocked"
    record_directory = record_path if record_path.is_dir() else record_path.parent
    record_directory.mkdir(parents=True, exist_ok=True)
    atomic_json(record_directory / f"provider-gate-{new_id('record')}.json", result, overwrite=False)
    result["record_path"] = str(record_directory)
    return result


def headers_accept_event_stream(api_key: str) -> dict[str, str]:
    return {**_headers(api_key), "Accept": "text/event-stream"}