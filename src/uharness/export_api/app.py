"""FastAPI read-only API over verified, immutable published data."""

from __future__ import annotations

import hmac
import re
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse

from ..util import require_safe_component
from ..util import require_safe_component

DIGEST = re.compile(r"^[0-9a-f]{64}$")


def create_app(export_root: Path, export_token: str, source_id: str = "vps-01") -> FastAPI:
    if not export_token:
        raise ValueError("export token cannot be empty")
    app = FastAPI(title="U-Harness Export API", version="0.1.0", docs_url=None, redoc_url=None)
    exports_dir = export_root / "exports"
    blobs_dir = export_root / "blobs" / "sha256"

    def authenticate(request: Request) -> None:
        authorization = request.headers.get("Authorization")
        if not authorization:
            raise HTTPException(status_code=401, detail="bearer token required", headers={"WWW-Authenticate": "Bearer"})
        scheme, separator, token = authorization.partition(" ")
        if not separator or scheme.lower() != "bearer" or not token:
            raise HTTPException(status_code=401, detail="invalid authorization scheme", headers={"WWW-Authenticate": "Bearer"})
        if not hmac.compare_digest(token, export_token):
            raise HTTPException(status_code=403, detail="invalid export token")

    def read_latest() -> dict[str, Any]:
        path = export_root / "latest.json"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="no published export")
        import json
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    @app.get("/v1/health", dependencies=[Depends(authenticate)])
    def health() -> dict[str, Any]:
        latest = read_latest()
        return {"status": "ok", "source_id": latest.get("source_id", source_id), "latest_export_id": latest["export_id"]}

    @app.get("/v1/exports/latest", dependencies=[Depends(authenticate)])
    def latest(include_active: bool = Query(default=False)) -> dict[str, Any]:
        if include_active:
            raise HTTPException(status_code=400, detail="active checkpoints are not published in v0.1.0")
        return read_latest()

    @app.get("/v1/exports", dependencies=[Depends(authenticate)])
    def exports(cursor: str | None = None, limit: int = Query(default=100, ge=1, le=100)) -> dict[str, Any]:
        manifests = []
        for path in exports_dir.glob("*/manifest.json"):
            import json
            with path.open("r", encoding="utf-8") as handle:
                manifests.append(json.load(handle))
        manifests.sort(key=lambda item: (item["created_at"], item["export_id"]))
        if cursor:
            matching = [index for index, item in enumerate(manifests) if item["export_id"] == cursor]
            if not matching:
                raise HTTPException(status_code=400, detail="unknown pagination cursor")
            manifests = manifests[matching[0] + 1 :]
        page = manifests[:limit]
        next_cursor = page[-1]["export_id"] if len(manifests) > limit and page else None
        return {
            "exports": [
                {
                    "export_id": item["export_id"],
                    "source_id": item["source_id"],
                    "created_at": item["created_at"],
                    "watermark": item["watermark"],
                    "content_fingerprint": item["content_fingerprint"],
                    "completeness": item["completeness"],
                }
                for item in page
            ],
            "next_cursor": next_cursor,
        }

    @app.get("/v1/exports/{export_id}/manifest", dependencies=[Depends(authenticate)])
    def manifest(export_id: str) -> dict[str, Any]:
        try:
            require_safe_component(export_id, "export_id")
        except ValueError as error:
            raise HTTPException(status_code=400, detail="invalid export ID") from error
        path = exports_dir / export_id / "manifest.json"
        if not path.is_file() or path.is_symlink():
            raise HTTPException(status_code=404, detail="export not found")
        import json
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
        if value.get("export_id") != export_id:
            raise HTTPException(status_code=500, detail="export identity mismatch")
        return value

    @app.get("/v1/blobs/{digest}", dependencies=[Depends(authenticate)])
    def blob(digest: str) -> FileResponse:
        if not DIGEST.fullmatch(digest):
            raise HTTPException(status_code=400, detail="invalid blob SHA-256")
        path = blobs_dir / digest[:2] / digest
        if not path.is_file() or path.is_symlink():
            raise HTTPException(status_code=404, detail="blob not found")
        return FileResponse(
            path,
            media_type="application/octet-stream",
            headers={
                "ETag": f'"{digest}"',
                "Cache-Control": "private, immutable",
                "X-Content-SHA256": digest,
            },
        )

    return app
