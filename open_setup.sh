#!/usr/bin/env bash
# =============================================================================
# MagnifyData OPEN-SOURCE EDITION -- one-command setup for macOS / Linux. Run from this folder:
#   ./open_setup.sh              the database and the app
#   ./open_setup.sh --local-ai   also the local model service (Ollama)
# Writes .env.open once (random passwords and keys -- never shown; KEEP the file), starts everything, prepares
# the database and, when sign-in is on, creates the first administrator. Running it again is safe.
# =============================================================================
set -euo pipefail
cd "$(dirname "$0")"
LOCAL_AI=0
for arg in "$@"; do
  case "$arg" in
    --local-ai) LOCAL_AI=1 ;;
    *) echo "Unknown option: $arg (use --local-ai)"; exit 2 ;;
  esac
done
command -v docker >/dev/null 2>&1 || { echo "Docker is not installed or not running. Install it, start it, then run this again."; exit 2; }
secret() { head -c "$1" /dev/urandom | base64 | tr -d '\n'; }
if [ ! -f .env.open ]; then
  umask 077
  printf '%s\n' \
    "# MagnifyData open edition settings -- written by open_setup.sh. Keep this file; never send it to anyone." \
    "BYOD_DB_USER=magnifydata" \
    "BYOD_DB_NAME=magnifydata" \
    "BYOD_DB_PASSWORD=$(secret 24 | tr -d '+/=')" \
    "BYOD_CREDENTIAL_KEY=$(secret 32 | tr '+/' '-_')" \
    "SECRET_KEY=$(secret 32)" \
    "# The web port on this machine (the full MagnifyData uses 5000)." \
    "MAGNIFYDATA_OPEN_PORT=5001" \
    "# true = no sign-in: single user, this machine only (the port is published on 127.0.0.1). Sign-in for the" \
    "# open edition is not usable yet (DECISIONS.md #608) -- keep true until a release says otherwise." \
    "BYOD_AUTH_DISABLED=true" \
    "BYOD_UI_EXPLORER=true" > .env.open
  echo "Wrote .env.open (random passwords and keys)."
fi
mkdir -p exports byod_data   # byod_data: landed data
COMPOSE=(docker compose --env-file .env.open)
[ "$LOCAL_AI" = 1 ] && COMPOSE+=(--profile local-ai)

echo "Starting the MagnifyData open edition (the first time builds the image -- several minutes) ..."
"${COMPOSE[@]}" up -d --build
echo "Preparing the database ..."
"${COMPOSE[@]}" exec -T app python apply_schema.py
if ! grep -q '^BYOD_AUTH_DISABLED=true' .env.open; then
  if ! "${COMPOSE[@]}" exec -T app python docker/has_admin.py; then
    read -r -p "The first administrator -- your e-mail address: " EMAIL
    "${COMPOSE[@]}" exec app python ui/auth.py create-admin "$EMAIL"
  fi
fi
PORT=$(sed -n 's/^MAGNIFYDATA_OPEN_PORT=\([0-9]*\)$/\1/p' .env.open); PORT=${PORT:-5001}
echo
echo "The MagnifyData open edition is running: open http://localhost:$PORT"
[ "$LOCAL_AI" = 1 ] && echo "The local model service is running; choose a model under AI Configuration."
exit 0
