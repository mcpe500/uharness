#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ ! -f "${ROOT}/.env" ]]; then
  cp "${ROOT}/.env.example" "${ROOT}/.env"
  chmod 600 "${ROOT}/.env"
  echo "Created .env from .env.example. Review it before continuing." >&2
fi

set -a
# shellcheck disable=SC1091
. "${ROOT}/.env"
set +a

SUDO=""
if [[ ${EUID} -ne 0 ]]; then
  SUDO="sudo"
fi

DATA_DIR="${HOST_DATA_DIR:-/srv/u-harness/data}"
EXPORT_DIR="${HOST_EXPORT_DIR:-/srv/u-harness/export}"
SERVICE_UID="${SERVICE_UID:-10001}"
SERVICE_GID="${SERVICE_GID:-10001}"

${SUDO} install -d -m 2770 "${DATA_DIR}"
${SUDO} install -d -m 2770 "${DATA_DIR}/artifacts"
${SUDO} install -d -m 2770 "${DATA_DIR}/runtime"
${SUDO} install -d -m 2770 "${DATA_DIR}/trusted"
${SUDO} install -d -m 0700 "${EXPORT_DIR}"
${SUDO} chown "${SERVICE_UID}:${SERVICE_GID}" "${DATA_DIR}" "${DATA_DIR}/artifacts" "${DATA_DIR}/runtime" "${DATA_DIR}/trusted" "${EXPORT_DIR}"
${SUDO} chmod 2770 "${DATA_DIR}" "${DATA_DIR}/artifacts" "${DATA_DIR}/runtime" "${DATA_DIR}/trusted"
echo "The runner user must be a member of group ${SERVICE_GID}; existing nested files are not modified." >&2

if ! command -v docker >/dev/null 2>&1; then
  if [[ ! -f /etc/os-release ]] || ! grep -q '^VERSION_ID="24.04"' /etc/os-release; then
    echo "The official target is Ubuntu Server 24.04. Review the bootstrap steps before changing this host." >&2
  fi
  ${SUDO} apt-get update
  ${SUDO} apt-get install -y ca-certificates curl
  ${SUDO} install -d -m 0755 /etc/apt/keyrings
  ${SUDO} curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  ${SUDO} chmod a+r /etc/apt/keyrings/docker.asc
  ARCH="$(dpkg --print-architecture)"
  CODENAME="$(. /etc/os-release && echo "${VERSION_CODENAME}")"
  echo "deb [arch=${ARCH} signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${CODENAME} stable" \
    | ${SUDO} tee /etc/apt/sources.list.d/docker.list >/dev/null
  ${SUDO} apt-get update
  ${SUDO} apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "Docker Compose v2 plugin is required." >&2
  exit 1
fi

if ! id -nG "$(id -un)" | tr ' ' '\n' | grep -qx docker; then
  echo "Add ${USER} to the docker group and start a new shell:" >&2
  echo "  sudo usermod -aG docker ${USER}" >&2
fi

for secret_path in "${ZAI_API_KEY_FILE:-/run/secrets/zai_api_key}" "${EXPORT_TOKEN_FILE:-/run/secrets/export_token}"; do
  if [[ -L "${secret_path}" ]]; then
    echo "Secret path must not be a symlink: ${secret_path}" >&2
    exit 1
  fi
  if [[ ! -e "${secret_path}" ]]; then
    if [[ ! -d "$(dirname "${secret_path}")" ]]; then
      ${SUDO} install -d -m 0755 "$(dirname "${secret_path}")"
    fi
    ${SUDO} install -m 600 -o "${SERVICE_UID}" -g "${SERVICE_GID}" /dev/null "${secret_path}"
    echo "Created an empty secret file: ${secret_path}. Fill it before use." >&2
  else
    echo "Existing secret ownership was not changed: ${secret_path}. Ensure service UID ${SERVICE_UID} can read it." >&2
  fi
done

echo "Bootstrap preparation complete. No firewall, public listener, campaign, or provider call was started."
