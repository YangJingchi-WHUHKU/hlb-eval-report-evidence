#!/usr/bin/env bash
# Stage the sealed vals-aligned-v2 setup + 120-task batch infra onto BM2 under /pfs1.
# Also supports copying (never deleting) datasets/vendor/venv from /data onto /pfs1
# so ZERO new bytes are written under /data and future runs have zero /data dependency.
#
# Default mode is DRY-RUN. Pass `--confirm` ONLY after explicit user approval.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BM2_USER="yangjingchi"
BM2_HOST="120.48.132.74"
BM2_PORT="10024"
SSH_KEY="$HOME/.ssh/id_ed25519_yjc"
REMOTE_ROOT="/pfs1/agentic-posttraining/yangjingchi/vals-120-eval"
SSH_CMD="ssh -i $SSH_KEY -o IdentitiesOnly=yes -o BatchMode=yes -p $BM2_PORT"

CONFIRM=0
if [[ "${1:-}" == "--confirm" ]]; then
  CONFIRM=1
fi

RSYNC_FLAGS=(-av --itemize-changes)
if [[ "$CONFIRM" -eq 0 ]]; then
  RSYNC_FLAGS+=(--dry-run)
  echo "=== DRY-RUN MODE (no remote files modified; pass --confirm after user approval) ==="
else
  echo "=== APPLY MODE (--confirm given) ==="
fi

echo "Local root : $ROOT"
echo "Remote root: ${BM2_USER}@${BM2_HOST}:${REMOTE_ROOT}"
echo

SCRIPTS=(
  run_vals_smoke.py
  vals_batch_120.py
  bm2_run_vals_120.sh
  hlab_execution.py
  hlab_model_library.py
  hlab_tools.py
  hlab_compaction.py
  hlab_observation.py
  harness_checkpoint.py
  request_trace.py
  resume_assets.py
  byte_snapshot.py
  lab_exec_channel.py
  docker_podman_compat.py
  evidence_contract.py
)

CONFIGS=(
  vals-aligned-v2.json
  rollout-matrix-120-v1.json
  rollout-matrix-v1.json
  inferhub-registry-v1.yaml
)

PRIOR_AUDIT="audit/g4-vals-all-rows-v7.json"

echo "=== Local SHA256 manifest ==="
(cd "$ROOT" && shasum -a 256 "${CONFIGS[@]/#/configs/}" "${SCRIPTS[@]/#/scripts/}" "$PRIOR_AUDIT")
echo

if [[ "$CONFIRM" -eq 1 ]]; then
  $SSH_CMD "${BM2_USER}@${BM2_HOST}" "
    set -euo pipefail
    mkdir -p '$REMOTE_ROOT'/{configs,scripts,datasets,vendor,results,audit,runtime/tmp,runtime/venvs}
    # Copy read-only datasets + vendor + venv onto /pfs1 (never writes to /data; leaves /data untouched until you approve cleanup)
    if [ ! -d '$REMOTE_ROOT/datasets/harvey-initial-813305193c0c/tasks' ]; then
      echo '[bm2] copying datasets onto /pfs1...'
      rsync -a /data/yangjingchi/official-evals-g4/work/datasets/harvey-initial-813305193c0c/ '$REMOTE_ROOT/datasets/harvey-initial-813305193c0c/'
    fi
    if [ ! -d '$REMOTE_ROOT/vendor/harvey-labs-v1.4.0' ]; then
      echo '[bm2] copying vendor onto /pfs1...'
      rsync -a /data/yangjingchi/official-evals-g4/work/vendor/harvey-labs-v1.4.0/ '$REMOTE_ROOT/vendor/harvey-labs-v1.4.0/'
      rsync -a /data/yangjingchi/official-evals-g4/work/vendor/model-library/ '$REMOTE_ROOT/vendor/model-library/'
    fi
  "
fi

echo "=== Sync configs/ ==="
rsync "${RSYNC_FLAGS[@]}" -e "$SSH_CMD" \
  "${CONFIGS[@]/#/$ROOT/configs/}" \
  "$ROOT/$PRIOR_AUDIT" \
  "${BM2_USER}@${BM2_HOST}:${REMOTE_ROOT}/configs/"

echo
echo "=== Sync scripts/ ==="
rsync "${RSYNC_FLAGS[@]}" -e "$SSH_CMD" \
  "${SCRIPTS[@]/#/$ROOT/scripts/}" \
  "${BM2_USER}@${BM2_HOST}:${REMOTE_ROOT}/scripts/"

if [[ "$CONFIRM" -eq 1 ]]; then
  echo
  echo "=== Remote SHA256 verification ==="
  $SSH_CMD "${BM2_USER}@${BM2_HOST}" "cd '$REMOTE_ROOT' && shasum -a 256 ${CONFIGS[*]/#/configs/} configs/g4-vals-all-rows-v7.json ${SCRIPTS[*]/#/scripts/}"
fi
