#!/usr/bin/env bash
# =============================================================================
# (Phase 1 QA): serves the web UI with gunicorn, a production server -- not Flask's built-in
# development server (which Flask says is not for production).
#
# ONE process with several threads: the app keeps some state in memory (background implementation runs, the live
# progress stream) that several processes would split between them. Started from the project folder (/app), like
# `python ui/app.py` was, so relative paths such as exports/ stay where they were; ui/ is put on the import path.
#
# BYOD_UI_DEBUG=true starts the development server instead (auto-reload, the debugger) -- only on a developer's own
# machine, never where anyone else can reach the port.
# =============================================================================
set -euo pipefail

PORT="${BYOD_WEB_PORT:-5000}"

if [ "${BYOD_UI_DEBUG:-false}" = "true" ]; then
    echo "[web] BYOD_UI_DEBUG=true -- Flask's DEVELOPMENT server on port ${PORT} (your own machine only)"
    exec python ui/app.py
fi

echo "[web] gunicorn on port ${PORT}: 1 process, ${BYOD_WEB_THREADS:-8} threads"
exec gunicorn --pythonpath ui --bind "0.0.0.0:${PORT}" \
    --workers 1 --worker-class gthread --threads "${BYOD_WEB_THREADS:-8}" \
    --timeout 300 --graceful-timeout 30 \
    --access-logfile - --error-logfile - \
    app:app
