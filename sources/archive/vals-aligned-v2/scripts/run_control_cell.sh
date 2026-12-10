#!/usr/bin/env bash
# Runs one VALS-aligned control cell.
# Usage: run_control_cell.sh <run-id> <result-cap|none>
# Writes only inside runs/vals-aligned-v2/. Never to /tmp.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$ROOT/runs/vals-aligned-v2"
DATA="$WORK/datasets/harvey-initial-813305193c0c"

RUN_ID="${1:?run-id required}"
CAP="${2:?result cap required ('none' or an integer)}"

# Endpoint: the profile pins the public inferhub address; the local relay is
# flaky (launchd status 255), so do not silently fall back to it.
export HLAB_OPENAI_BASE_URL="http://180.76.174.151:8744/v1"
export LAB_ROOT="$DATA"

# Identity key: read from the DSH credential store, never printed, never committed.
if [ -z "${INFERHUB_API_KEY:-}" ]; then
  export INFERHUB_API_KEY="$(grep -oE 'sk-[A-Za-z0-9_-]{8,}' "$HOME/.dsh/web/.credentials.yaml" | head -1)"
fi
[ -n "$INFERHUB_API_KEY" ] || { echo "no inferhub key available" >&2; exit 2; }

export PYTHONPATH="$ROOT/scripts:$ROOT/vendor/harvey-labs-v1.4.0:$ROOT/vendor/model-library"
export LAB_SANDBOX_ENGINE=docker

cd "$ROOT"
PY="${HLAB_PYTHON:-python3}"
exec "$PY" scripts/run_vals_smoke.py \
  --execution-root "$WORK" \
  --profile vals-aligned-v2.json \
  --task antitrust-competition/analyze-antitrust-hsr-strategy \
  --model kimi-k3-1 \
  --run-id "$RUN_ID" \
  --result-cap "$CAP"
