"""Console entry point for the baseline gateway."""

from __future__ import annotations

import os
from pathlib import Path

import uvicorn

from ..config import Settings, read_secret_file
from ..storage.database import Database
from .app import create_app


def main() -> None:
    os.umask(0o007)
    settings = Settings.from_env()
    key_path = os.environ.get("ZAI_API_KEY_FILE")
    if not key_path:
        raise RuntimeError("ZAI_API_KEY_FILE is required")
    provider_key = read_secret_file(Path(key_path))
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    database = Database(settings.data_dir / "uharness.sqlite", settings.source_id)
    app = create_app(
        settings,
        database,
        settings.data_dir / "artifacts",
        provider_key,
    )
    uvicorn.run(
        app,
        host=os.environ.get("GATEWAY_BIND", "0.0.0.0"),
        port=int(os.environ.get("GATEWAY_PORT", "8080")),
        access_log=False,
    )


if __name__ == "__main__":
    main()
