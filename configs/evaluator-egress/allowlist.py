"""mitmproxy addon for the evaluator egress proxy.

Only URLs listed in allowed-urls.txt are forwarded, by exact match. Every connection,
request, response and TLS failure is appended to /logs/egress.jsonl and fsynced, so the
runner can attach the events of each evaluation to its research record.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from mitmproxy import http

ALLOWLIST = Path("/addon/allowed-urls.txt")
LOG = Path("/logs/egress.jsonl")
ALLOWED = {
    line.strip() for line in ALLOWLIST.read_text(encoding="utf-8").splitlines()
    if line.strip() and not line.lstrip().startswith("#")
}


def _log(event: str, **fields: object) -> None:
    record = {"time": time.time(), "event": event, **fields}
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def load(loader: object) -> None:
    _log("proxy_started", allowed=sorted(ALLOWED))


def http_connect(flow: http.HTTPFlow) -> None:
    _log("connect", host=flow.request.host, port=flow.request.port)


def request(flow: http.HTTPFlow) -> None:
    url = flow.request.pretty_url
    allowed = url in ALLOWED
    _log("request", method=flow.request.method, url=url, allowed=allowed)
    if not allowed:
        flow.response = http.Response.make(
            403, b"blocked by the U-Harness evaluator egress allowlist", {"Content-Type": "text/plain"})


def response(flow: http.HTTPFlow) -> None:
    _log("response", url=flow.request.pretty_url, status=flow.response.status_code)


def tls_failed_client(data: object) -> None:
    conn = getattr(data, "conn", None)
    _log("tls_failed_client", sni=getattr(conn, "sni", None), error=str(getattr(conn, "error", "")))
