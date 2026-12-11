"""Recursive secret redaction for durable research records."""

from __future__ import annotations

import re
from typing import Any, Iterable

REDACTED = "[REDACTED]"
SENSITIVE_KEYS = {
    "authorization",
    "proxy-authorization",
    "api_key",
    "apikey",
    "api-key",
    "token",
    "access_token",
    "refresh_token",
    "bearer_token",
    "experimental_bearer_token",
    "cookie",
    "set-cookie",
    "secret",
    "password",
    "credential",
    "credentials",
    "x-api-key",
}
BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")


class Redactor:
    """Redact known keys and exact configured secrets without inventing content."""

    policy_version = "v1"

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self.secrets = tuple(sorted({s for s in secrets if s}, key=len, reverse=True))
        self.count = 0

    def text(self, value: str) -> str:
        result = BEARER_PATTERN.sub("Bearer [REDACTED]", value)
        if result != value:
            self.count += 1
        for secret in self.secrets:
            occurrences = result.count(secret)
            if occurrences:
                result = result.replace(secret, REDACTED)
                self.count += occurrences
        return result

    def value(self, value: Any) -> Any:
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for key, item in value.items():
                normalized = str(key).lower().replace("-", "_")
                if normalized in {entry.replace("-", "_") for entry in SENSITIVE_KEYS} or any(
                    marker in normalized for marker in ("api_key", "secret", "password", "credential")
                ):
                    result[str(key)] = REDACTED
                    self.count += 1
                else:
                    result[str(key)] = self.value(item)
            return result
        if isinstance(value, (list, tuple)):
            return [self.value(item) for item in value]
        if isinstance(value, str):
            return self.text(value)
        return value


def redact(value: Any, secrets: Iterable[str] = ()) -> Any:
    return Redactor(secrets).value(value)
