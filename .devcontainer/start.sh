#!/usr/bin/env bash
set -euo pipefail

PORT="${PANEL_MAESTRO_PORT:-5050}"
HEALTH_URL="http://127.0.0.1:${PORT}/api/health"

is_running() {
  curl -fsS --max-time 2 "${HEALTH_URL}" >/dev/null 2>&1
}

if ! is_running; then
  nohup gunicorn wsgi:app \
    --bind "0.0.0.0:${PORT}" \
    --workers 1 \
    --threads 8 \
    --timeout 180 \
    > /tmp/panel_maestro.log 2>&1 &

  for _ in $(seq 1 15); do
    if is_running; then
      break
    fi
    sleep 1
  done
fi

if [ -n "${CODESPACE_NAME:-}" ] && command -v gh >/dev/null 2>&1; then
  gh codespace ports visibility "${PORT}:public" -c "${CODESPACE_NAME}" >/dev/null 2>&1 || true
  echo "Panel Maestro CREATA disponible en: https://${CODESPACE_NAME}-${PORT}.app.github.dev"
else
  echo "Panel Maestro CREATA escuchando en: http://127.0.0.1:${PORT}"
fi
