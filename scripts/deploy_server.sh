#!/usr/bin/env bash

set -Eeuo pipefail

PROJECT_ROOT="${PROJECT_ROOT:-$(pwd)}"
FRONTEND_ROOT="${PROJECT_ROOT}/frontend-admin"
STATIC_ROOT="${PROJECT_ROOT}/nginx/static/admin-v2"
COMPOSE_FILE="${PROJECT_ROOT}/docker-compose.server.yml"

if ! command -v docker >/dev/null 2>&1; then
  echo "docker is required on the server." >&2
  exit 1
fi

if docker compose version >/dev/null 2>&1; then
  COMPOSE_CMD=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE_CMD=(docker-compose)
else
  echo "docker compose or docker-compose is required on the server." >&2
  exit 1
fi

cd "${PROJECT_ROOT}"

mkdir -p "${STATIC_ROOT}"

docker run --rm \
  -v "${PROJECT_ROOT}:/workspace" \
  -w /workspace/frontend-admin \
  node:22-alpine \
  sh -lc "npm ci && npm run build"

find "${STATIC_ROOT}" -mindepth 1 -maxdepth 1 ! -name '.gitkeep' -exec rm -rf {} +
cp -R "${FRONTEND_ROOT}/dist/." "${STATIC_ROOT}/"

VERSION_FILE="${PROJECT_ROOT}/VERSION"
BUILD_NUMBER_FILE="${PROJECT_ROOT}/.build_number"
BUILD_INFO_FILE="${PROJECT_ROOT}/build_info.json"

RAW_VERSION="1.3.0+81"
if [ -f "${VERSION_FILE}" ]; then
  RAW_VERSION="$(tr -d '[:space:]' < "${VERSION_FILE}")"
fi

APP_VERSION="${RAW_VERSION%%+*}"
if [[ "${RAW_VERSION}" == *"+"* ]]; then
  BASE_BUILD_NUMBER="${RAW_VERSION#*+}"
else
  BASE_BUILD_NUMBER="1"
fi

if ! [[ "${BASE_BUILD_NUMBER}" =~ ^[0-9]+$ ]]; then
  BASE_BUILD_NUMBER="1"
fi

if [ -n "${BUILD_NUMBER:-}" ] && [[ "${BUILD_NUMBER}" =~ ^[0-9]+$ ]]; then
  NEXT_BUILD_NUMBER="${BUILD_NUMBER}"
elif [ -f "${BUILD_NUMBER_FILE}" ]; then
  STORED_BUILD_NUMBER="$(tr -d '[:space:]' < "${BUILD_NUMBER_FILE}")"
  if [[ "${STORED_BUILD_NUMBER}" =~ ^[0-9]+$ ]]; then
    NEXT_BUILD_NUMBER=$((STORED_BUILD_NUMBER + 1))
  else
    NEXT_BUILD_NUMBER="${BASE_BUILD_NUMBER}"
  fi
  if [ "${NEXT_BUILD_NUMBER}" -lt "${BASE_BUILD_NUMBER}" ]; then
    NEXT_BUILD_NUMBER="${BASE_BUILD_NUMBER}"
  fi
else
  NEXT_BUILD_NUMBER="${BASE_BUILD_NUMBER}"
fi

GIT_SHA="${GIT_SHA:-$(git rev-parse --short HEAD 2>/dev/null || echo unknown)}"
BUILT_AT="${BUILT_AT:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}"

export APP_VERSION
export BUILD_NUMBER="${NEXT_BUILD_NUMBER}"
export GIT_SHA
export BUILT_AT

cat > "${BUILD_INFO_FILE}" <<EOF
{
  "version": "${APP_VERSION}",
  "build_number": ${BUILD_NUMBER},
  "full_version": "${APP_VERSION}+${BUILD_NUMBER}",
  "git_sha": "${GIT_SHA}",
  "built_at": "${BUILT_AT}"
}
EOF

echo "Deploying Hotong API v${APP_VERSION}+${BUILD_NUMBER} (sha=${GIT_SHA}, built_at=${BUILT_AT})"

"${COMPOSE_CMD[@]}" -f "${COMPOSE_FILE}" up -d --build
echo "${BUILD_NUMBER}" > "${BUILD_NUMBER_FILE}"
