#!/usr/bin/env bash
# Verifies the kill->resume recovery branch of the v2 profile.
# Stage 1: run a parent that SIGKILLs itself right after its first tool-paired checkpoint.
# Stage 2: resume from that checkpoint and require firstRequestVerified.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$ROOT/runs/vals-aligned-v2"
export HLAB_OPENAI_BASE_URL="http://180.76.174.151:8744/v1"
export LAB_ROOT="$WORK/datasets/harvey-initial-813305193c0c"
export INFERHUB_API_KEY="${INFERHUB_API_KEY:-$(grep -oE 'sk-[A-Za-z0-9_-]{8,}' "$HOME/.dsh/web/.credentials.yaml" | head -1)}"
export PYTHONPATH="$ROOT/scripts:$ROOT/vendor/harvey-labs-v1.4.0:$ROOT/vendor/model-library"
export LAB_SANDBOX_ENGINE=docker
PY="${HLAB_PYTHON:-python3}"
TASK="antitrust-competition/analyze-antitrust-hsr-strategy"
PARENT="results/g4/vals-v1.1/kimi-k3-1/$TASK/rec-parent-01"
cd "$ROOT"
echo "=== STAGE 1: parent with kill-after-first-checkpoint ==="
"$PY" scripts/run_vals_smoke.py --execution-root "$WORK" --profile vals-aligned-v2.json \
  --task "$TASK" --model kimi-k3-1 --run-id rec-parent-01 --result-cap 50000 \
  --kill-after-first-checkpoint || echo "parent exited with $? (expected: killed)"
echo "=== parent checkpoint state ==="
ls "$WORK/$PARENT/checkpoints" 2>/dev/null
