"""Fail-closed transparent Responses proxy with ordered, sanitized telemetry."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ..config import Settings
from ..disk import InsufficientDiskSpace, ensure_free_disk
from ..providers.zai import responses_url
from ..security import Redactor
from ..storage.artifacts import SessionArtifacts
from ..storage.database import Database
from ..telemetry.streaming import EventDeduplicator, SSEDecoder, SSEEvent
from ..telemetry.usage import normalize_usage
from ..util import canonical_bytes, new_id, sha256_bytes, utc_now

HOP_BY_HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "content-length", "host",
}

# Shell results arrive as function calls; the freeform apply_patch tool is a custom tool call.
TOOL_OUTPUT_TYPES = {"function_call_output", "custom_tool_call_output"}
# Plain-text formats written by the pinned Codex CLI 0.175.0. Recheck them when the pin changes.
CODEX_HEADER = re.compile(r"(?:Chunk ID|Wall time|Exit code): ")
CODEX_EXIT_CODE = re.compile(r"(?:Exit code:|Process exited with code) (-?\d+)")
CODEX_FAILURE_PREFIXES = (
    "apply_patch verification failed: ", "failed to parse apply_patch: ",
    "exec_command failed: ", "execution error: ",
)


def _search_tool(value: Any) -> bool:
    """Check tool declarations and choices, never prompt text or ordinary arguments."""
    if isinstance(value, list):
        return any(map(_search_tool, value))
    if isinstance(value, dict):
        return any(_search_tool(value.get(k)) for k in ("type", "name", "function", "tools", "allowed_tools"))
    return isinstance(value, str) and value.lower().replace("-", "_").startswith("web_search")


def _response_headers(response: httpx.Response) -> dict[str, str]:
    return {
        key: value for key, value in response.headers.items()
        if key.lower() not in HOP_BY_HOP_HEADERS and key.lower() not in {"set-cookie", "content-encoding"}
    }


def _close_journals(artifacts: SessionArtifacts) -> None:
    """Release the per-request journal handles; every appended line is already fsynced."""
    for handle in artifacts._channels.values():
        handle.close()
    artifacts._channels.clear()


def _codex_text_outcome(text: str) -> tuple[bool | None, int | None, str | None]:
    """Read the header Codex writes above "Output:", never the command output below it."""
    if text.startswith(CODEX_FAILURE_PREFIXES):
        return True, None, "failed"
    if CODEX_HEADER.match(text):
        for line in text.splitlines():
            if line == "Output:":
                break
            match = CODEX_EXIT_CODE.fullmatch(line)
            if match:
                exit_code = int(match.group(1))
                return exit_code != 0, exit_code, None
    return None, None, None


def _action_outcome(output: Any) -> tuple[bool | None, int | None, str | None]:
    """Read only explicit tool outcomes; other text never implies success or failure."""
    if isinstance(output, str):
        try:
            output = json.loads(output)
        except json.JSONDecodeError:
            return _codex_text_outcome(output)
    if not isinstance(output, dict):
        return None, None, None
    candidates = [output]
    for key in ("metadata", "result"):
        if isinstance(output.get(key), dict):
            candidates.append(output[key])
    for candidate in candidates:
        exit_code = candidate.get("exit_code", candidate.get("exitCode"))
        failed = candidate.get("failed")
        success = candidate.get("success")
        status = candidate.get("status")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            return exit_code != 0, exit_code, status
        if isinstance(failed, bool):
            return failed, None, status
        if isinstance(success, bool):
            return not success, None, status
        if status in {"failed", "error"}:
            return True, None, status
        if status in {"completed", "succeeded", "success"}:
            return False, None, status
    return None, None, None


class Gateway:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        artifact_root: Path,
        provider_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.database = database
        self.artifact_root = artifact_root
        self.provider_key = provider_key
        self.transport = transport
        self.redactor = Redactor([provider_key])

    def authenticate(self, request: Request) -> dict[str, Any]:
        session_id = request.headers.get("X-UHarness-Session-Id")
        authorization = request.headers.get("Authorization", "")
        scheme, separator, token = authorization.partition(" ")
        if not session_id or not separator or scheme.lower() != "bearer" or not token:
            raise HTTPException(status_code=401, detail="session bearer authentication required")
        session = self.database.session_by_token(session_id, sha256_bytes(token.encode("utf-8")))
        if session is None:
            raise HTTPException(status_code=403, detail="invalid session credentials")
        self.redactor.secrets = tuple(sorted({*self.redactor.secrets, token}, key=len, reverse=True))
        if session["state"] != "running" or session["telemetry_status"] == "failed":
            raise HTTPException(status_code=409, detail="session is not accepting new model calls")
        return session

    def artifacts(self, session: dict[str, Any]) -> SessionArtifacts:
        # The runner creates revision zero before starting Codex. Resolve its experiment here.
        rows = self.database.query(
            "SELECT experiments.id FROM experiments JOIN run_slots ON run_slots.experiment_id=experiments.id JOIN sessions ON sessions.slot_id=run_slots.id WHERE sessions.id=?",
            (session["id"],),
        )
        if not rows:
            raise RuntimeError("session experiment not found")
        base = self.artifact_root / "experiments" / rows[0]["id"] / "sessions" / session["id"] / str(session["revision"])
        if not base.is_dir():
            raise FileNotFoundError(f"session artifact directory is missing: {base}")
        instance = SessionArtifacts.__new__(SessionArtifacts)
        instance.root = self.artifact_root
        instance.experiment_id = rows[0]["id"]
        instance.session_id = session["id"]
        instance.revision = session["revision"]
        instance.base = base
        instance._channels = {}
        instance._finalized = False
        return instance

    def telemetry_failed(self, session_id: str, error: Exception) -> None:
        try:
            self.database.mark_telemetry_failed(session_id, str(error)[:2000])
        except Exception:
            # Persistence may be unavailable; callers still fail closed without upstream calls.
            pass

    def _usage_fields(self, response: dict[str, Any] | None) -> dict[str, Any]:
        usage = normalize_usage(None if response is None else response.get("usage"))
        return {
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cached_tokens": usage.cached_input_tokens,
            "reasoning_tokens": usage.reasoning_output_tokens,
            "raw_usage_json": None if usage.raw_usage is None else canonical_bytes(usage.raw_usage).decode("utf-8"),
            "usage_status": usage.status,
        }

    def _finalize_response(
        self,
        session_id: str,
        request_id: str,
        call_id: str,
        response: dict[str, Any] | None,
        status: str,
        http_status: int | None,
        started_monotonic: float,
        response_ref: str | None,
        error_type: str | None = None,
    ) -> None:
        fields = self._usage_fields(response)
        invocation_status = "unknown"
        if http_status is not None:
            invocation_status = "completed" if 200 <= http_status < 300 else "rejected"
        finish_reason = None
        provider_id = None
        model_returned = None
        if response is not None:
            provider_id = response.get("id")
            model_returned = response.get("model")
            finish_reason = response.get("status")
            if response.get("incomplete_details"):
                finish_reason = response["incomplete_details"].get("reason", finish_reason)
            if isinstance(response.get("error"), dict):
                finish_reason = response["error"].get("code") or finish_reason
        if status == "completed" and response and response.get("status") in ("failed", "incomplete"):
            status = "response_" + response["status"]
        self.database.update_model_call(
            call_id,
            provider_request_id=provider_id,
            model_returned=model_returned,
            ended_at=utc_now(),
            duration_ms=int((time.monotonic() - started_monotonic) * 1000),
            status=status,
            invocation_status=invocation_status,
            finish_reason=finish_reason,
            http_status=http_status,
            error_type=error_type,
            response_ref=response_ref,
            **fields,
        )
        if fields["usage_status"] != "complete":
            self.database.record_gap(
                session_id,
                "missing_or_partial_provider_usage",
                f"usage={fields['usage_status']}; status={status}; http={http_status}; "
                f"error={error_type}; finish={finish_reason}; token total is unknown",
                request_id,
            )
        self.database.update_request(request_id, status)

    async def responses(self, request: Request) -> Response:
        session = self.authenticate(request)
        try:
            ensure_free_disk(self.settings.data_dir, self.settings.min_free_disk_gib)
        except InsufficientDiskSpace as error:
            self.database.record_gap(session["id"], "disk_gate", str(error))
            raise HTTPException(status_code=507, detail="insufficient free disk; model call blocked") from error

        body = await request.body()
        if len(body) > self.settings.max_request_bytes:
            raise HTTPException(status_code=413, detail="request body too large")
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise HTTPException(status_code=400, detail="request must be UTF-8 JSON") from error
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Responses request must be a JSON object")
        if payload.get("model") != self.settings.model:
            raise HTTPException(status_code=409, detail="requested model differs from frozen baseline")
        if (any(_search_tool(payload.get(k)) for k in ("tools", "tool_choice", "functions", "function_call", "allowed_tools"))
                or "web_search_options" in payload or payload.get("web_search") not in (None, False, "disabled")):
            self.database.record_gap(session["id"], "search_tool_blocked", "search disabled by protocol")
            raise HTTPException(status_code=409, detail="search disabled by protocol")
        streaming = payload.get("stream", False)
        if not isinstance(streaming, bool):
            raise HTTPException(status_code=400, detail="stream must be boolean")

        request_id = new_id("request")
        inbound_ref = f"requests/{request_id}/inbound.json"
        upstream_request_ref = f"requests/{request_id}/upstream-request.json"
        artifacts = self.artifacts(session)
        try:
            self.database.create_request(session["id"], inbound_ref, request_id)
            artifacts.write_json(inbound_ref, self.redactor.value(payload))
            artifacts.write_json(
                upstream_request_ref,
                {
                    "endpoint": responses_url(self.settings.provider_base_url),
                    "headers": self.redactor.value(dict(request.headers)),
                    "payload": self.redactor.value(payload),
                },
            )
            artifacts.append(
                "requests",
                {
                    "event_id": new_id("event"), "sequence": None, "source_id": self.settings.source_id,
                    "session_id": session["id"], "timestamp": utc_now(), "type": "request.started",
                    "request_id": request_id, "streaming": streaming,
                },
            )
            await self._record_request_actions(artifacts, session["id"], request_id, payload)
            call_id = self.database.start_model_call(
                request_id, responses_url(self.settings.provider_base_url), self.settings.model, streaming, upstream_request_ref
            )
        except Exception as error:
            _close_journals(artifacts)
            self.telemetry_failed(session["id"], error)
            raise HTTPException(status_code=503, detail="telemetry persistence failed; provider call blocked") from error

        headers = {
            "Authorization": f"Bearer {self.provider_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if streaming else "application/json",
            "X-UHarness-Request-ID": request_id,
        }
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.settings.request_timeout_seconds),
            transport=self.transport,
            follow_redirects=False,
        )
        upstream_request = client.build_request(
            "POST", responses_url(self.settings.provider_base_url), content=body, headers=headers
        )
        started = time.monotonic()
        try:
            upstream = await client.send(upstream_request, stream=streaming)
        except Exception as error:
            try:
                artifacts.append(
                    "errors",
                    {"event_id": new_id("event"), "timestamp": utc_now(), "type": "transport.error",
                     "session_id": session["id"], "request_id": request_id, "error": type(error).__name__},
                )
                self._finalize_response(
                    session["id"], request_id, call_id, None, "transport_error", None, started, None, type(error).__name__
                )
            finally:
                _close_journals(artifacts)
                await client.aclose()
            raise HTTPException(status_code=502, detail="provider transport failed; invocation outcome unknown") from error

        if not streaming:
            try:
                content = await upstream.aread()
                response_ref = f"requests/{request_id}/upstream-response.json"
                try:
                    response_payload: dict[str, Any] | None = upstream.json()
                    if not isinstance(response_payload, dict):
                        response_payload = None
                except (json.JSONDecodeError, UnicodeDecodeError):
                    response_payload = None
                artifacts.write_json(
                    response_ref,
                    {
                        "status_code": upstream.status_code,
                        "headers": self.redactor.value(dict(upstream.headers)),
                        "body": self.redactor.value(response_payload) if response_payload is not None else self.redactor.text(content.decode("utf-8", errors="replace")),
                    },
                )
                status = "completed" if upstream.is_success else "provider_error"
                self._finalize_response(
                    session["id"], request_id, call_id, response_payload, status,
                    upstream.status_code, started, response_ref,
                )
                return Response(
                    content=content,
                    status_code=upstream.status_code,
                    headers=_response_headers(upstream),
                    media_type=upstream.headers.get("content-type"),
                )
            except Exception as error:
                self.telemetry_failed(session["id"], error)
                raise HTTPException(status_code=503, detail="response telemetry persistence failed") from error
            finally:
                _close_journals(artifacts)
                await upstream.aclose()
                await client.aclose()

        if not upstream.is_success:
            try:
                content = await upstream.aread()
                response_payload = None
                try:
                    candidate = upstream.json()
                    response_payload = candidate if isinstance(candidate, dict) else None
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass
                response_ref = f"requests/{request_id}/upstream-response.json"
                artifacts.write_json(response_ref, {"status_code": upstream.status_code, "body": self.redactor.value(response_payload)})
                self._finalize_response(
                    session["id"], request_id, call_id, response_payload, "provider_error",
                    upstream.status_code, started, response_ref,
                )
            finally:
                _close_journals(artifacts)
                await upstream.aclose()
                await client.aclose()
            return Response(content=content, status_code=upstream.status_code, headers=_response_headers(upstream))

        async def forward() -> Any:
            decoder = SSEDecoder()
            deduplicator = EventDeduplicator()
            completed: dict[str, Any] | None = None
            terminal_status = "stream_interrupted"
            response_ref: str | None = None

            def state() -> dict[str, Any]:
                return {
                    "source_id": self.settings.source_id,
                    "session_id": session["id"],
                    "request_id": request_id,
                }

            def handle_event(event: SSEEvent, event_payload: Any) -> dict[str, Any] | None:
                nonlocal completed, terminal_status
                identity = deduplicator.identity(event, event_payload)
                admitted = deduplicator.admit(identity, event_payload)
                event_type = event_payload.get("type", event.event) if isinstance(event_payload, dict) else "sse"
                local_event_id = f"{request_id}:sse:{identity}"
                artifacts.append(
                    "events",
                    {
                        "event_id": local_event_id,
                        "sequence": None,
                        "timestamp": utc_now(),
                        "type": event_type,
                        "provider_event_id": identity,
                        "duplicate": not admitted,
                        "payload": self.redactor.value(event_payload),
                        **state(),
                    },
                )
                self.database.record_event(
                    local_event_id, session["id"],
                    event_type, f"events.jsonl.gz#{local_event_id}", None if admitted else identity,
                )
                if not admitted or not isinstance(event_payload, dict):
                    return None
                if event_type in ("response.completed", "response.incomplete", "response.failed"):
                    candidate = event_payload.get("response")
                    if not isinstance(candidate, dict):
                        raise ValueError("terminal event lacks response object")
                    status = {"response.completed": "completed", "response.failed": "response_failed",
                              "response.incomplete": "response_incomplete"}[event_type]
                    if completed is not None and (status != terminal_status or canonical_bytes(completed) != canonical_bytes(candidate)):
                        raise ValueError("conflicting terminal events")
                    terminal_status = status
                    return candidate
                return None

            chunk_number = 0
            try:
                async for chunk in upstream.aiter_raw():
                    chunk_number += 1
                    # Persistence precedes forwarding and therefore fails closed.
                    artifacts.append(
                        "upstream-stream",
                        {
                            "event_id": f"{request_id}:raw:{chunk_number}",
                            "sequence": chunk_number,
                            "timestamp": utc_now(),
                            "type": "raw_chunk",
                            "encoding": "utf-8-lossy",
                            "data": self.redactor.text(chunk.decode("utf-8", errors="replace")),
                            **state(),
                        },
                    )
                    for event in decoder.feed(chunk):
                        if event.data == "[DONE]":
                            continue
                        candidate = handle_event(event, event.json_data())
                        if candidate is not None:
                            completed = candidate
                    yield chunk
                for event in decoder.finish():
                    if event.data == "[DONE]":
                        continue
                    candidate = handle_event(event, event.json_data())
                    if candidate is not None:
                        completed = candidate
                response_ref = f"requests/{request_id}/upstream-response.json"
                artifacts.write_json(
                    response_ref,
                    {"status_code": upstream.status_code, "headers": self.redactor.value(dict(upstream.headers)), "response": self.redactor.value(completed)},
                )
                self._finalize_response(
                    session["id"], request_id, call_id, completed, terminal_status,
                    upstream.status_code, started, response_ref, "MissingTerminalEvent" if completed is None else None,
                )
            except asyncio.CancelledError:
                self._finalize_response(
                    session["id"], request_id, call_id, completed, "client_disconnected",
                    upstream.status_code, started, response_ref,
                )
                raise
            except Exception as error:
                try:
                    artifacts.append("errors", {
                        "event_id": new_id("event"), "timestamp": utc_now(), "type": "stream.interrupted",
                        "error": type(error).__name__,
                        **state(),
                    })
                    self._finalize_response(
                        session["id"], request_id, call_id, completed, "stream_interrupted",
                        upstream.status_code, started, response_ref, type(error).__name__,
                    )
                except Exception as persistence_error:
                    self.telemetry_failed(session["id"], persistence_error)
                raise
            finally:
                _close_journals(artifacts)
                await upstream.aclose()
                await client.aclose()

        return StreamingResponse(
            forward(),
            status_code=upstream.status_code,
            headers=_response_headers(upstream),
            media_type=upstream.headers.get("content-type", "text/event-stream"),
        )

    async def _record_request_actions(
        self, artifacts: SessionArtifacts, session_id: str, request_id: str, payload: dict[str, Any]
    ) -> None:
        inputs = payload.get("input", [])
        if not isinstance(inputs, list):
            return
        for item in inputs:
            if not isinstance(item, dict) or item.get("type") not in TOOL_OUTPUT_TYPES:
                continue
            provider_call_id = item.get("call_id")
            if not isinstance(provider_call_id, str) or not provider_call_id:
                continue
            output = item.get("output")
            failed, exit_code, status = _action_outcome(output)
            action_id = f"{session_id}:{provider_call_id}"
            action_ref = f"requests/{request_id}/actions/{sha256_bytes(action_id.encode('utf-8'))}.json"
            artifacts.write_json(action_ref, self.redactor.value({"call_id": provider_call_id, "output": output}))
            if failed is None:
                self.database.record_gap(
                    session_id, "unknown_tool_outcome",
                    f"tool result {provider_call_id} has no explicit outcome; not counted as a repair",
                    request_id,
                )
                continue
            self.database.record_action(
                session_id, request_id, action_id, failed,
                tool_name=str(item.get("name") or item["type"]),
                output_ref=action_ref, exit_code=exit_code, status=status,
            )
            artifacts.append("request-actions", {
                "event_id": new_id("event"), "timestamp": utc_now(), "source_id": self.settings.source_id,
                "session_id": session_id, "request_id": request_id, "action_id": action_id,
                "failed": failed, "repair_rounds": self.database.repair_rounds(session_id),
            })


def create_app(
    settings: Settings,
    database: Database,
    artifact_root: Path,
    provider_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    app = FastAPI(title="U-Harness Baseline Gateway", version="0.1.0", docs_url=None, redoc_url=None)
    gateway = Gateway(settings, database, artifact_root, provider_key, transport)

    @app.post("/v1/responses")
    async def responses(request: Request) -> Response:
        return await gateway.responses(request)

    @app.exception_handler(404)
    async def not_found(request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"detail": "not found"}, status_code=404)

    return app
