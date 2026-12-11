"""Incremental SSE parsing and duplicate detection without stream reordering."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ..util import canonical_bytes, sha256_bytes


@dataclass(frozen=True)
class SSEEvent:
    data: str
    event: str | None
    event_id: str | None
    retry: int | None

    def json_data(self) -> Any:
        return json.loads(self.data)


@dataclass
class SSEDecoder:
    """Decode UTF-8 SSE incrementally, including split code points and CRLF."""

    _bytes: bytearray = field(default_factory=bytearray)
    _data: list[str] = field(default_factory=list)
    _event: str | None = None
    _event_id: str | None = None
    _retry: int | None = None

    def feed(self, chunk: bytes) -> list[SSEEvent]:
        self._bytes.extend(chunk)
        events: list[SSEEvent] = []
        while True:
            newline = self._bytes.find(b"\n")
            if newline < 0:
                break
            raw_line = bytes(self._bytes[:newline])
            del self._bytes[: newline + 1]
            if raw_line.endswith(b"\r"):
                raw_line = raw_line[:-1]
            line = raw_line.decode("utf-8")
            if line == "":
                event = self._dispatch()
                if event is not None:
                    events.append(event)
            else:
                self._line(line)
        return events

    def finish(self) -> list[SSEEvent]:
        if self._bytes:
            line = bytes(self._bytes).decode("utf-8")
            self._bytes.clear()
            if line.endswith("\r"):
                line = line[:-1]
            self._line(line)
        event = self._dispatch()
        return [event] if event is not None else []

    def _line(self, line: str) -> None:
        if line.startswith(":"):
            return
        field_name, separator, value = line.partition(":")
        if separator and value.startswith(" "):
            value = value[1:]
        if not separator:
            value = ""
        if field_name == "data":
            self._data.append(value)
        elif field_name == "event":
            self._event = value
        elif field_name == "id":
            if "\x00" not in value:
                self._event_id = value
        elif field_name == "retry":
            try:
                self._retry = int(value)
            except ValueError:
                pass

    def _dispatch(self) -> SSEEvent | None:
        if not self._data:
            self._event = None
            return None
        event = SSEEvent("\n".join(self._data), self._event, self._event_id, self._retry)
        self._data.clear()
        self._event = None
        self._event_id = None
        self._retry = None
        return event


class EventDeduplicator:
    """Retain duplicates as observations while admitting each logical event once."""

    def __init__(self) -> None:
        self._digests: dict[str, str] = {}

    @staticmethod
    def identity(event: SSEEvent, payload: Any) -> str:
        if event.event_id:
            return event.event_id
        if isinstance(payload, dict):
            response = payload.get("response")
            response_id = response.get("id") if isinstance(response, dict) else payload.get("id")
            sequence = payload.get("sequence_number")
            if response_id is not None and sequence is not None:
                return f"{response_id}:{sequence}:{payload.get('type', event.event or '')}"
        return f"anonymous:{sha256_bytes(canonical_bytes(payload))}"

    def admit(self, identity: str, payload: Any) -> bool:
        digest = sha256_bytes(canonical_bytes(payload))
        previous = self._digests.get(identity)
        if previous is None:
            self._digests[identity] = digest
            return True
        if previous != digest:
            raise ValueError(f"conflicting duplicate SSE event: {identity}")
        return False


def completed_response(events: list[SSEEvent]) -> dict[str, Any] | None:
    """Return the unique completed Responses payload, rejecting conflicts."""
    deduplicator = EventDeduplicator()
    completed: dict[str, Any] | None = None
    for event in events:
        payload = event.json_data()
        if not isinstance(payload, dict):
            continue
        event_type = payload.get("type", event.event)
        if event_type != "response.completed":
            continue
        response = payload.get("response")
        if not isinstance(response, dict):
            raise ValueError("response.completed lacks a response object")
        if completed is not None and canonical_bytes(completed) != canonical_bytes(response):
            raise ValueError("multiple conflicting completed responses")
        completed = response
    return completed
