#!/usr/bin/env bash
# Local development server.
# Runs the FastAPI web server against ./db/history.db, without nginx.
# Usage: bash scripts/dev.sh

set -euo pipefail
cd "$(dirname "$0")/.."

DB="$(pwd)/db/history.db"
if [[ ! -f "$DB" ]]; then
    echo "ERROR: $DB not found — copy history.db from the Pi first."
    exit 1
fi

export RSBS_DB_PATH="$DB"
# RSBS_ROOT_PATH keeps its default, /stats: the SPA is built for that prefix, and
# the server also answers under it without nginx.
unset RSBS_ROOT_PATH

echo "Starting web server → http://127.0.0.1:8080/stats/"
echo "  DB: $DB"
VENV="$(pwd)/.venv"
if [[ -d "$VENV" ]]; then
    UVICORN="$VENV/bin/uvicorn"
else
    UVICORN="uvicorn"
fi

exec "$UVICORN" readsbstats.web:app --host 127.0.0.1 --port 8080 --reload
