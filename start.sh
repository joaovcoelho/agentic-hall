#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${AGENTIC_HALL_PORT:-7337}"
DATA_DIR="${AGENTIC_HALL_DATA_DIR:-$HOME/.agentic-hall}"

echo "Starting Agentic Hall on http://127.0.0.1:${PORT}"
echo "Data & token dir: ${DATA_DIR}"
echo "To view your UI unlock token: cat ${DATA_DIR}/token"
echo ""
exec python3 "${DIR}/server.py" --host 127.0.0.1 --port "${PORT}" --data-dir "${DATA_DIR}"
