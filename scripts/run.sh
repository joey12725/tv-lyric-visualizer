#!/usr/bin/env bash
# Start the portal (web app + engine) with the project's virtualenv.
#   scripts/run.sh                 real engine, falls back to the test pattern if it cannot start
#   scripts/run.sh --engine fake   test pattern only
#   scripts/run.sh --port 9000
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
PY="${PYTHON:-.venv/bin/python}"
if [ ! -x "$PY" ]; then
  echo "No virtualenv at .venv. Create it with: uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e ." >&2
  exit 1
fi
exec "$PY" -m portal --host "${HOST:-0.0.0.0}" --port "${PORT:-8787}" "$@"
