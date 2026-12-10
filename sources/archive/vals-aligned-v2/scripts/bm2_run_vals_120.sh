#!/usr/bin/env bash
# BM2 preflight + launch + live-scale helper for the 120-task multi-model VALS v2 batch.
# Everything writes ONLY under `/pfs1/agentic-posttraining/yangjingchi/vals-120-eval` (NEVER /data or /).
# Automatically adopts the 36 already-verified VALS cells (`configs/g4-vals-all-rows-v7.json`),
# so only the remaining 324 new cells (108 new tasks x 3 models) execute!
#
# Usage (on BM2 as non-root `yangjingchi`):
#   bash scripts/bm2_run_vals_120.sh preflight                 # Health check + dry-run plan
#   bash scripts/bm2_run_vals_120.sh pilot --execute           # Run first 9 new cells (3 tasks x 3 models) in tmux
#   bash scripts/bm2_run_vals_120.sh full --execute            # Run all 324 remaining cells (starts at 12, hot-scalable!)
#   bash scripts/bm2_run_vals_120.sh scale 24                  # Live-ramp concurrency to 24 (or 48 / 96) without restart!
#   bash scripts/bm2_run_vals_120.sh status                    # Print live batch-status.json summary
set -euo pipefail

MODE="${1:-preflight}"
shift || true

WORK_ROOT="/pfs1/agentic-posttraining/yangjingchi/vals-120-eval"
VENV_PY="/data/yangjingchi/official-evals-g4/work/runtime/venvs/vals-lab-core-v1.4.0/bin/python"
ENDPOINT="${HLAB_OPENAI_BASE_URL:-http://192.168.65.52:8001/v1}"
PRIOR_ADOPT="$WORK_ROOT/configs/g4-vals-all-rows-v7.json"
MAX_ACTIVE="${HLAB_MAX_ACTIVE:-12}"
PER_MODEL_CAPS="${HLAB_PER_MODEL_CAPS:-glm-5-3-flash=6,deepseek-v41-flash-1017=6,kimi-k3-1=4}"
KEEP_CKPTS="${HLAB_KEEP_LAST_CHECKPOINTS:-2}"

case "$MODE" in
  preflight)
    echo "=== 1. Host, user, storage ==="
    echo "USER=$(whoami) HOST=$(hostname) NPROC=$(nproc)"
    free -h | head -2
    df -h /pfs1 /data /
    echo "=== 2. Docker & frozen sandbox digest ==="
    docker image inspect lab-sandbox:latest --format '{{json .RepoDigests}}'
    echo "=== 3. Python venv check ==="
    "$VENV_PY" -c "import anthropic, openai, lab_core, model_library; print('venv OK: anthropic', anthropic.__version__, 'openai', openai.__version__)"
    echo "=== 4. Internal inferhub reachability ==="
    if [[ -n "${INFERHUB_API_KEY:-}" ]]; then
      curl -s -m 10 -H "Authorization: Bearer $INFERHUB_API_KEY" "$ENDPOINT/models" -o /dev/null -w "GET $ENDPOINT/models -> HTTP %{http_code}\n"
    else
      echo "WARN: INFERHUB_API_KEY not set (must be sk-... before --execute)"
    fi
    echo "=== 5. Dry-run batch plan (with prior 36 cells adopted) ==="
    "$VENV_PY" "$WORK_ROOT/scripts/vals_batch_120.py" \
      --execution-root "$WORK_ROOT" \
      --python "$VENV_PY" \
      --endpoint "$ENDPOINT" \
      --adopt-prior-vals "$PRIOR_ADOPT" \
      --max-active "$MAX_ACTIVE" \
      --per-model-caps "$PER_MODEL_CAPS" \
      --keep-last-checkpoints "$KEEP_CKPTS"
    ;;
  pilot)
    SESSION="vals120-pilot"
    CMD="export INFERHUB_API_KEY=\"\$INFERHUB_API_KEY\"; cd '$WORK_ROOT' && '$VENV_PY' scripts/vals_batch_120.py --execution-root '$WORK_ROOT' --batch-id vals-120-pilot-v1 --python '$VENV_PY' --endpoint '$ENDPOINT' --adopt-prior-vals '$PRIOR_ADOPT' --task-limit 4 --max-active 9 --per-model-caps 'glm-5-3-flash=3,deepseek-v41-flash-1017=3,kimi-k3-1=3' --keep-last-checkpoints '$KEEP_CKPTS' $*"
    if [[ " $* " == *" --execute "* ]]; then
      [[ -n "${INFERHUB_API_KEY:-}" ]] || { echo "ERROR: export INFERHUB_API_KEY=sk-... first" >&2; exit 2; }
      tmux new-session -d -s "$SESSION" "bash -lc '$CMD'"
      echo "Launched tmux session: $SESSION (attach via: tmux attach -t $SESSION)"
    else
      echo "DRY-RUN command (add --execute to launch in tmux $SESSION):"
      echo "  $CMD"
    fi
    ;;
  full)
    SESSION="vals120-full"
    CMD="export INFERHUB_API_KEY=\"\$INFERHUB_API_KEY\"; cd '$WORK_ROOT' && '$VENV_PY' scripts/vals_batch_120.py --execution-root '$WORK_ROOT' --batch-id vals-120-v1 --python '$VENV_PY' --endpoint '$ENDPOINT' --adopt-prior-vals '$PRIOR_ADOPT' --max-active '$MAX_ACTIVE' --per-model-caps '$PER_MODEL_CAPS' --keep-last-checkpoints '$KEEP_CKPTS' $*"
    if [[ " $* " == *" --execute "* ]]; then
      [[ -n "${INFERHUB_API_KEY:-}" ]] || { echo "ERROR: export INFERHUB_API_KEY=sk-... first" >&2; exit 2; }
      tmux new-session -d -s "$SESSION" "bash -lc '$CMD'"
      echo "Launched tmux session: $SESSION (attach via: tmux attach -t $SESSION)"
    else
      echo "DRY-RUN command (add --execute to launch in tmux $SESSION):"
      echo "  $CMD"
    fi
    ;;
  scale)
    TARGET="${1:?Specify target maxActive: e.g. 24, 48, or 96}"
    BATCH_ID="${2:-vals-120-v1}"
    CTRL="$WORK_ROOT/audit/$BATCH_ID/runtime-control.json"
    # Distribute generously per model: deepseek (3 instances) gets 45%, glm (1 idle instance) gets 40%, kimi (1 busy instance) gets 25% (capped dynamically)
    python3 - "$CTRL" "$TARGET" <<'PY'
import json, sys, os
ctrl_path, target = sys.argv[1], int(sys.argv[2])
ds = max(6, int(round(target * 0.45)))
glm = max(6, int(round(target * 0.40)))
kimi = max(4, min(24, int(round(target * 0.25))))
payload = {
    "note": f"Scaled live to maxActive={target}",
    "maxActive": target,
    "perModelCaps": {
        "deepseek-v41-flash-1017": ds,
        "glm-5-3-flash": glm,
        "kimi-k3-1": kimi,
    },
    "stop": False,
}
os.makedirs(os.path.dirname(ctrl_path), exist_ok=True)
tmp = ctrl_path + ".pending"
open(tmp, "w").write(json.dumps(payload, indent=2) + "\n")
os.replace(tmp, ctrl_path)
print("Updated", ctrl_path, "->", json.dumps(payload))
PY
    ;;
  status)
    for f in "$WORK_ROOT"/audit/vals-120-*/batch-status.json; do
      [ -f "$f" ] && { echo "=== $f ==="; cat "$f"; }
    done
    ;;
  *)
    echo "Usage: $0 {preflight|pilot|full|scale <N> [batch-id]|status} [--execute]" >&2
    exit 2
    ;;
esac
