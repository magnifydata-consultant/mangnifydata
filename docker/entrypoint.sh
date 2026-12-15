#!/usr/bin/env bash
# =============================================================================
# Waits for the BYOD PostgreSQL metadata repository to accept connections,
# then hands off to whatever CMD/command was given to the container.
#
# This is a belt-and-suspenders check on top of docker-compose's
# `depends_on: condition: service_healthy` -- it protects the same app image
# when run standalone (`docker run`) or against an external Postgres that
# compose isn't managing.
# =============================================================================
set -euo pipefail

MAX_ATTEMPTS=30
SLEEP_SECONDS=2

echo "[entrypoint] Waiting for PostgreSQL at ${BYOD_DB_HOST:-localhost}:${BYOD_DB_PORT:-5432} ..."

attempt=0
until python -c "
import sys
import database
sys.exit(0 if database.ping() else 1)
" 2>/dev/null; do
    attempt=$((attempt + 1))
    if [ "$attempt" -ge "$MAX_ATTEMPTS" ]; then
        echo "[entrypoint] PostgreSQL not reachable after ${MAX_ATTEMPTS} attempts. Giving up."
        exit 1
    fi
    echo "[entrypoint] Not ready yet (attempt ${attempt}/${MAX_ATTEMPTS}) -- retrying in ${SLEEP_SECONDS}s..."
    sleep "$SLEEP_SECONDS"
done

echo "[entrypoint] PostgreSQL is reachable."

# best-effort RETRY of the Dockerfile's own tiktoken
# pre-cache, which only ever gets ONE chance, at build time. Build-time
# and container-runtime network access are not guaranteed to be the same --
# a build behind one proxy/network context can differ from what a running
# container can reach (seen for real: the Dockerfile's pre-cache silently
# failed, per its own `|| echo ...`, yet the RUNNING container's egress
# turned out to reach the same tiktoken CDN fine). Runs once per container
# start, a few seconds max, NEVER blocks or fails startup either way --
# embedding_budget.py's chars/2 fallback already handles a cache that's
# still missing after this, exactly as before.
TIKTOKEN_CACHE_DIR="${TIKTOKEN_CACHE_DIR:-/opt/tiktoken_cache}"
if [ -z "$(find "$TIKTOKEN_CACHE_DIR" -type f 2>/dev/null)" ]; then
    echo "[entrypoint] tiktoken cache empty -- retrying the encoding download once (a few seconds, non-blocking)..."
    if timeout 10 python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')" 2>/dev/null; then
        echo "[entrypoint] tiktoken encoding cached -- embedding_budget.py will use accurate token counts this run."
    else
        echo "[entrypoint] tiktoken encoding still unreachable -- embedding_budget.py will use its chars/2 fallback estimate (limits are still respected either way)."
    fi
else
    echo "[entrypoint] tiktoken cache already present."
fi

echo "[entrypoint] Starting: $*"
exec "$@"
