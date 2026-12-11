"""Console entry point for the export API."""

from __future__ import annotations

import os
from pathlib import Path

import uvicorn

from ..config import Settings, read_secret_file
from .app import create_app


def main() -> None:
    settings = Settings.from_env()
    token_path = os.environ.get("EXPORT_TOKEN_FILE")
    if not token_path:
        raise RuntimeError("EXPORT_TOKEN_FILE is required")
    token = read_secret_file(Path(token_path))
    app = create_app(settings.export_dir, token, settings.source_id)
    uvicorn.run(
        app,
        host=os.environ.get("EXPORT_BIND", "0.0.0.0"),
        port=int(os.environ.get("EXPORT_PORT", "8081")),
        access_log=False,
    )


if __name__ == "__main__":
    main()
