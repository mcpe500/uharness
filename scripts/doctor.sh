#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"

status=0

check() {
  local label="$1"
  local value="$2"
  if [[ -n "${value}" ]]; then
    printf '%-30s %s\n' "${label}" "${value}"
  else
    printf '%-30s MISSING\n' "${label}"
    status=1
  fi
}

check_variable() {
  local label="$1"
  local value="$2"
  if [[ -n "${value}" ]]; then
    printf '%-30s %s\n' "${label}" "${value}"
  else
    printf '%-30s MISSING\n' "${label}"
    status=1
  fi
}

if [[ ! -f .env ]]; then
  echo "MISSING .env" >&2
  exit 2
fi

set -a
# shellcheck disable=SC1091
. ./.env
set +a

check_variable NODE_ID "${NODE_ID:-}"
check_variable CLOUD_PROVIDER "${CLOUD_PROVIDER:-}"
check_variable CLOUD_MODEL "${CLOUD_MODEL:-}"
check_variable CLOUD_BASE_URL "${CLOUD_BASE_URL:-}"
check_variable HOST_DATA_DIR "${HOST_DATA_DIR:-}"
check_variable HOST_EXPORT_DIR "${HOST_EXPORT_DIR:-}"
check_variable TELEMETRY_FAILURE_POLICY "${TELEMETRY_FAILURE_POLICY:-}"
check_variable BENCHMARK_CONCURRENCY "${BENCHMARK_CONCURRENCY:-}"

if [[ "${CLOUD_MODEL:-}" != "glm-5.3-flash" ]]; then
  echo "CLOUD_MODEL must stay glm-5.3-flash" >&2
  status=1
fi
if [[ "${CLOUD_BASE_URL:-}" != "https://api.z.ai/api/v1" ]]; then
  echo "CLOUD_BASE_URL must stay https://api.z.ai/api/v1" >&2
  status=1
fi
if [[ "${TELEMETRY_FAILURE_POLICY:-}" != "stop" ]]; then
  echo "TELEMETRY_FAILURE_POLICY must be stop" >&2
  status=1
fi
if [[ "${BENCHMARK_CONCURRENCY:-}" != "1" ]]; then
  echo "BENCHMARK_CONCURRENCY must be 1 for v0.1.0" >&2
  status=1
fi

if docker info >/dev/null 2>&1; then
  check docker.running yes
else
  check docker.running no
  status=1
fi

if docker compose version >/dev/null 2>&1; then
  check docker.compose yes
else
  check docker.compose no
  status=1
fi

for secret_path in "${ZAI_API_KEY_FILE:-/run/secrets/zai_api_key}" "${EXPORT_TOKEN_FILE:-/run/secrets/export_token}"; do
  if [[ -f "${secret_path}" ]]; then
    mode="$(stat -c '%a' "${secret_path}")"
    check "${secret_path}" "${mode}"
    if [[ "${mode}" != "600" ]]; then
      echo "${secret_path} must be mode 600" >&2
      status=1
    fi
  else
    check "${secret_path}" "MISSING"
    status=1
  fi
done

exit "${status}"