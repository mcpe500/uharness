#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"

if [[ ! -f .env ]]; then
  echo "Run ./scripts/bootstrap.sh first to create .env and host directories." >&2
  exit 2
fi

python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -e '.[benchmark]'

docker compose build --pull
docker compose up -d gateway export-api

echo "Gateway and export API containers started."
echo "Next: prepare the dataset, then run a small pilot."