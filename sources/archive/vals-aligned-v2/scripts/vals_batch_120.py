#!/usr/bin/env python3
"""High-throughput concurrent batch controller for 120-task multi-model VALS v2 rollouts.

Designed for BM2 (/pfs1/agentic-posttraining/yangjingchi/vals-120-eval) using the
sealed `vals-aligned-v2.json` execution profile and `run_vals_smoke.py`.

Key properties:
- Does NOT run automatically without `--execute` (default is `--dry-run` plan preview).
- Enforces BM2 resource admission gates (1-min load < max_load, MemAvailable >= min_mem_gib,
  filesystem free space >= min_disk_gib, and refuses `/data` or `/` when < min_disk_gib).
- Per-model concurrency caps (e.g. glm:6, deepseek:6, kimi:3) plus global max_active cap
  so high-throughput models aren't blocked by slower single-instance models.
- Idempotent resume: skips cells that already have a valid terminal receipt (`status=returned`,
  `finish_reason=finish_tool`, `containerCleanupVerified=True`, `completeTransportObserved=True`,
  and all required outputs present & OOXML readable). Failed cells can be retried with a fresh
  attempt suffix (`-r2`, `-r3`) without ever overwriting previous receipts/traces.
- Rolling checkpoint retention (`--keep-last-checkpoints 2`) keeps checkpoint 0001 + latest 2,
  preventing O(T^2) state.json disk blowup while preserving exact recovery proofs.
- Judge stays strictly disabled (`judgeRequestsSent=0`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_per_model_caps(spec: str | None) -> dict[str, int]:
    caps: dict[str, int] = {}
    if not spec:
        return caps
    for item in spec.split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            raise ValueError(f"Invalid per-model cap entry (expected model=N): {item}")
        model, raw = item.split("=", 1)
        val = int(raw.strip())
        if val < 1:
            raise ValueError(f"Per-model cap must be >= 1: {item}")
        caps[model.strip()] = val
    return caps


def check_system_resources(work_root: Path, *, max_load: float, min_mem_gib: float, min_disk_gib: float) -> dict:
    load1 = None
    mem_avail_gib = None
    if Path("/proc/loadavg").is_file():
        load1 = float(Path("/proc/loadavg").read_text().split()[0])
    elif hasattr(os, "getloadavg"):
        load1 = float(os.getloadavg()[0])

    if Path("/proc/meminfo").is_file():
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                mem_avail_gib = int(line.split()[1]) / (1024 * 1024)
                break

    usage = shutil.disk_usage(work_root)
    disk_free_gib = usage.free / (1024 ** 3)

    load_ok = load1 is None or load1 < max_load
    mem_ok = mem_avail_gib is None or mem_avail_gib >= min_mem_gib
    disk_ok = disk_free_gib >= min_disk_gib
    admit = load_ok and mem_ok and disk_ok
    reasons = []
    if not load_ok and load1 is not None:
        reasons.append(f"load1={load1:.2f}>={max_load}")
    if not mem_ok and mem_avail_gib is not None:
        reasons.append(f"memAvailableGiB={mem_avail_gib:.1f}<{min_mem_gib}")
    if not disk_ok:
        reasons.append(f"diskFreeGiB={disk_free_gib:.1f}<{min_disk_gib}")
    return {
        "load1": round(load1, 2) if load1 is not None else None,
        "memAvailableGiB": round(mem_avail_gib, 2) if mem_avail_gib is not None else None,
        "diskFreeGiB": round(disk_free_gib, 2),
        "thresholds": {"maxLoad": max_load, "minMemGiB": min_mem_gib, "minDiskGiB": min_disk_gib},
        "admit": admit,
        "reasons": reasons,
    }


def is_valid_terminal_receipt(receipt_path: Path, expected_profile_sha: str) -> tuple[bool, str]:
    if not receipt_path.is_file():
        return False, "missing_receipt"
    try:
        d = json.loads(receipt_path.read_text())
    except Exception as e:
        return False, f"corrupt_receipt:{type(e).__name__}"
    if d.get("status") != "returned":
        return False, f"status={d.get('status')}"
    if d.get("profileSha256") != expected_profile_sha:
        return False, "profile_sha_mismatch"
    if d.get("judgeRequestsSent") != 0:
        return False, "judge_nonzero"
    if d.get("completeTransportObserved") is not True:
        return False, "transport_incomplete"
    if d.get("containerCleanupVerified") is not True:
        return False, "cleanup_unverified"
    nr = d.get("nativeResult") or {}
    if nr.get("finish_reason") != "finish_tool":
        return False, f"finish_reason={nr.get('finish_reason')}"
    reqs = d.get("requiredOutputs") or []
    if not reqs or not all(r.get("present") is True and r.get("ooxmlReadable") is not False for r in reqs):
        return False, "required_outputs_invalid"
    return True, "valid_returned"


def inspect_cell_state(cell_root: Path, base_run_id: str, expected_profile_sha: str) -> dict:
    """Inspect existing attempts under `cell_root` (base_run_id, base_run_id-r2, ...)."""
    if not cell_root.is_dir():
        return {"state": "pending", "nextRunId": base_run_id, "attempts": []}
    attempts = []
    for d in sorted(cell_root.iterdir()):
        if not d.is_dir():
            continue
        if d.name == base_run_id or re.fullmatch(re.escape(base_run_id) + r"-r\d+", d.name):
            rp = d / "receipt.json"
            ok, reason = is_valid_terminal_receipt(rp, expected_profile_sha)
            attempts.append({"runId": d.name, "dir": str(d), "valid": ok, "reason": reason})
            if ok:
                return {"state": "completed", "completedRunId": d.name, "attempts": attempts}
    # Determine next non-colliding retry run_id
    existing = {a["runId"] for a in attempts}
    if base_run_id not in existing:
        next_id = base_run_id
    else:
        n = 2
        while f"{base_run_id}-r{n}" in existing:
            n += 1
        next_id = f"{base_run_id}-r{n}"
    return {
        "state": "needs_retry" if attempts else "pending",
        "nextRunId": next_id,
        "attempts": attempts,
    }


def load_adopted_prior_units(adopted_path: Path | None) -> dict[tuple[str, str], dict]:
    """Load already-verified prior VALS cells (e.g., g4-vals-all-rows-v7.json) so we never re-run them."""
    if adopted_path is None or not adopted_path.is_file():
        return {}
    data = json.loads(adopted_path.read_text())
    adopted: dict[tuple[str, str], dict] = {}
    for cell in data.get("cells", []):
        ident = cell.get("unitIdentity") or []
        if len(ident) != 3 or ident[0] != "vals-v1.1":
            continue
        if cell.get("category") != "A" or cell.get("allChecksPassed") is not True:
            continue
        model, task = ident[1], ident[2]
        adopted[(model, task)] = {
            "sourceRunDir": cell.get("recovery") or cell.get("parent"),
            "recoveryReceiptSha256": cell.get("recoveryReceiptSha256"),
            "parentReceiptSha256": cell.get("parentReceiptSha256"),
            "profileSha256": cell.get("profileSha256"),
            "requiredOutputs": cell.get("requiredOutputs", []),
            "sourceManifest": str(adopted_path),
        }
    return adopted


def build_plan(
    work_root: Path,
    matrix_name: str,
    profile_name: str,
    namespace: str,
    models_filter: list[str] | None,
    task_limit: int | None,
    adopted_prior_path: Path | None = None,
) -> tuple[dict, str, list[dict]]:
    matrix_path = (work_root / "configs" / matrix_name).resolve()
    profile_path = (work_root / "configs" / profile_name).resolve()
    matrix = json.loads(matrix_path.read_text())
    profile = json.loads(profile_path.read_text())
    if profile.get("judgeEnabled") is not False:
        raise ValueError("Refusing to run batch with judgeEnabled != false")
    profile_sha = sha256_file(profile_path)
    adopted_prior = load_adopted_prior_units(adopted_prior_path)
    models = models_filter or list(matrix.get("models") or profile["modelIds"])
    for m in models:
        if m not in profile["modelIds"]:
            raise ValueError(f"Model {m} not in profile modelIds {profile['modelIds']}")
    tasks = list(matrix["tasks"])
    if task_limit is not None:
        tasks = tasks[:task_limit]

    cells = []
    # Round-robin order: interleave tasks across models so every model makes steady progress
    for idx, task in enumerate(tasks):
        for model in models:
            model_short = model.split("-")[0]
            base_run_id = f"b120-vals-{model_short}-{idx:03d}"
            cell_root = work_root / namespace / "vals-v1.1" / model / task
            if (model, task) in adopted_prior:
                status = {
                    "state": "adopted_prior",
                    "adopted": adopted_prior[(model, task)],
                    "attempts": [],
                }
            else:
                status = inspect_cell_state(cell_root, base_run_id, profile_sha)
            cells.append({
                "index": idx,
                "task": task,
                "model": model,
                "baseRunId": base_run_id,
                "cellRoot": cell_root,
                "status": status,
            })
    return profile, profile_sha, cells


class Batch120Controller:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.work_root = args.execution_root.resolve()
        self.script_root = Path(__file__).resolve().parents[1]
        self.adopted_prior_path = args.adopt_prior_vals.resolve() if args.adopt_prior_vals else None
        self.profile, self.profile_sha, self.cells = build_plan(
            self.work_root, args.matrix, args.profile, args.results_namespace, args.models, args.task_limit, self.adopted_prior_path
        )
        self.per_model_caps = parse_per_model_caps(args.per_model_caps)
        self.batch_dir = self.work_root / "audit" / args.batch_id
        self.batch_dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.batch_dir / "batch-events.jsonl"
        self.summary_path = self.batch_dir / "batch-status.json"
        self.completed_feed_path = self.batch_dir / "completed-units.jsonl"
        self.runtime_control_path = self.batch_dir / "runtime-control.json"
        self.current_max_active = args.max_active
        self.current_per_model_caps = dict(self.per_model_caps)
        self.stop_requested = False

    def reload_runtime_control(self):
        """Hot-reload live concurrency overrides (12 -> 24 -> 48 -> 96) without restarting batch."""
        if not self.runtime_control_path.is_file():
            return
        try:
            ctrl = json.loads(self.runtime_control_path.read_text())
        except Exception:
            return
        changed = {}
        new_max = ctrl.get("maxActive")
        if isinstance(new_max, int) and new_max >= 1 and new_max != self.current_max_active:
            changed["maxActive"] = {"from": self.current_max_active, "to": new_max}
            self.current_max_active = new_max
        new_caps = ctrl.get("perModelCaps")
        if isinstance(new_caps, dict):
            parsed = {str(k): int(v) for k, v in new_caps.items() if isinstance(v, int) and v >= 1}
            if parsed and parsed != self.current_per_model_caps:
                changed["perModelCaps"] = {"from": self.current_per_model_caps, "to": parsed}
                self.current_per_model_caps = parsed
        if ctrl.get("stop") is True and not self.stop_requested:
            self.stop_requested = True
            changed["stop"] = True
        if changed:
            self.emit("runtime_control_applied", changes=changed)

    def emit(self, kind: str, **payload):
        rec = {"at": datetime.now(timezone.utc).isoformat(), "kind": kind, **payload}
        with self.events_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()

    def append_completed_feed(self, cell: dict, run_id: str, receipt_path: Path):
        """Append one atomic JSONL record per completed unit so an external Judge can stream-ingest."""
        d = json.loads(receipt_path.read_text())
        run_dir = receipt_path.parent
        rec = {
            "schema": "vals-120-completed-unit-v1",
            "completedAt": datetime.now(timezone.utc).isoformat(),
            "unitIdentity": ["vals-v1.1", cell["model"], cell["task"]],
            "batchId": self.args.batch_id,
            "runId": run_id,
            "profileId": d["profile"]["profileId"],
            "profileSha256": d["profileSha256"],
            "runDir": str(run_dir),
            "outputDir": str(run_dir / "output"),
            "receiptPath": str(receipt_path),
            "receiptSha256": sha256_file(receipt_path),
            "taskRoot": str(self.work_root / "datasets/harvey-initial-813305193c0c/tasks"),
            "finishReason": (d.get("nativeResult") or {}).get("finish_reason"),
            "turnCount": (d.get("nativeResult") or {}).get("turn_count"),
            "requiredOutputs": d.get("requiredOutputs", []),
            "completeTransportObserved": d.get("completeTransportObserved"),
            "containerCleanupVerified": d.get("containerCleanupVerified"),
            "judgeRequestsSent": d.get("judgeRequestsSent", 0),
        }
        with self.completed_feed_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        api_key = env.get("INFERHUB_API_KEY") or env.get("KIMIXYZ_API_KEY") or env.get("OPENAI_API_KEY")
        if not api_key or not api_key.startswith("sk-"):
            raise RuntimeError("A valid sk-... INFERHUB_API_KEY is required in environment before --execute")
        env["INFERHUB_API_KEY"] = api_key
        env["HLAB_OPENAI_BASE_URL"] = self.args.endpoint
        env["HLAB_EXPECTED_PROFILE_SHA256"] = self.profile_sha
        env["LAB_SANDBOX_ENGINE"] = "docker"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["TMPDIR"] = str(self.work_root / "runtime/tmp")
        (self.work_root / "runtime/tmp").mkdir(parents=True, exist_ok=True)
        py_paths = [
            str(self.work_root / "scripts"),
            str(self.work_root / "vendor/harvey-labs-v1.4.0"),
            str(self.work_root / "vendor/model-library"),
        ]
        env["PYTHONPATH"] = ":".join(py_paths)
        return env

    def write_runtime_control_template(self):
        if not self.runtime_control_path.exists():
            payload = {
                "note": "Edit maxActive / perModelCaps live to ramp 12 -> 24 -> 48 -> 96 without restarting.",
                "maxActive": self.current_max_active,
                "perModelCaps": self.current_per_model_caps,
                "stop": False,
            }
            self.runtime_control_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    def write_status(self, active: dict, completed: int, failed: int, skipped: int, resources: dict):
        by_model = Counter()
        for c in self.cells:
            st = c["status"]["state"]
            by_model[f"{c['model']}:{st}"] += 1
        status = {
            "updatedAt": datetime.now(timezone.utc).isoformat(),
            "batchId": self.args.batch_id,
            "executionRoot": str(self.work_root),
            "profile": self.args.profile,
            "profileSha256": self.profile_sha,
            "matrix": self.args.matrix,
            "endpoint": self.args.endpoint,
            "judgeEnabled": False,
            "totalCells": len(self.cells),
            "completed": completed,
            "skippedAlreadyDone": skipped,
            "failedExhausted": failed,
            "activeCount": len(active),
            "currentMaxActive": self.current_max_active,
            "currentPerModelCaps": self.current_per_model_caps,
            "runtimeControlFile": str(self.runtime_control_path),
            "completedFeedFile": str(self.completed_feed_path),
            "activeCells": [
                {"runId": info["runId"], "model": info["cell"]["model"], "task": info["cell"]["task"], "pid": info["proc"].pid, "elapsedSec": round(time.time() - info["startedAt"], 1)}
                for info in active.values()
            ],
            "countsByModelState": dict(sorted(by_model.items())),
            "resources": resources,
        }
        tmp = self.summary_path.with_suffix(".json.pending")
        tmp.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp, self.summary_path)

    def dry_run_report(self) -> int:
        res = check_system_resources(
            self.work_root, max_load=self.args.max_load, min_mem_gib=self.args.min_mem_gib, min_disk_gib=self.args.min_disk_gib
        )
        counts = Counter(c["status"]["state"] for c in self.cells)
        by_model = Counter((c["model"], c["status"]["state"]) for c in self.cells)
        report = {
            "mode": "DRY_RUN (no processes spawned; pass --execute to run)",
            "batchId": self.args.batch_id,
            "executionRoot": str(self.work_root),
            "profile": self.args.profile,
            "profileSha256": self.profile_sha,
            "matrix": self.args.matrix,
            "resultsNamespace": self.args.results_namespace,
            "endpoint": self.args.endpoint,
            "python": str(self.args.python),
            "maxActive": self.args.max_active,
            "perModelCaps": self.per_model_caps,
            "keepLastCheckpoints": self.args.keep_last_checkpoints,
            "maxRetriesPerCell": self.args.max_retries,
            "judgeEnabled": False,
            "totalPlannedCells": len(self.cells),
            "stateCounts": dict(counts),
            "byModelState": {f"{m}:{s}": n for (m, s), n in sorted(by_model.items())},
            "systemResources": res,
            "sampleCommand": [
                str(self.args.python),
                str(self.work_root / "scripts/run_vals_smoke.py"),
                "--execution-root", str(self.work_root),
                "--profile", self.args.profile,
                "--matrix", self.args.matrix,
                "--results-namespace", self.args.results_namespace,
                "--keep-last-checkpoints", str(self.args.keep_last_checkpoints),
                "--task", self.cells[0]["task"] if self.cells else "<task>",
                "--model", self.cells[0]["model"] if self.cells else "<model>",
                "--run-id", self.cells[0]["status"].get("nextRunId", self.cells[0]["baseRunId"]) if self.cells else "<run-id>",
            ],
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    def run(self) -> int:
        if not self.args.execute:
            return self.dry_run_report()

        def handle_sig(signum, _frame):
            self.stop_requested = True
            self.emit("signal_received", signum=signum, note="Draining active workers; no new cells will be admitted.")

        signal.signal(signal.SIGINT, handle_sig)
        signal.signal(signal.SIGTERM, handle_sig)

        self.write_runtime_control_template()
        env = self.build_env()
        queue = []
        skipped = 0
        adopted_count = 0
        for c in self.cells:
            st = c["status"]["state"]
            if st == "completed":
                skipped += 1
            elif st == "adopted_prior":
                adopted_count += 1
                skipped += 1
            else:
                attempts_used = len(c["status"]["attempts"])
                if attempts_used <= self.args.max_retries:
                    queue.append(c)
                else:
                    c["status"]["state"] = "failed_exhausted"

        completed = skipped
        failed = sum(1 for c in self.cells if c["status"]["state"] == "failed_exhausted")
        active: dict[tuple[str, str], dict] = {}

        self.emit(
            "batch_started",
            totalCells=len(self.cells),
            queued=len(queue),
            skippedAlreadyDone=skipped,
            adoptedPriorUnits=adopted_count,
            maxActive=self.current_max_active,
            perModelCaps=self.current_per_model_caps,
            runtimeControlFile=str(self.runtime_control_path),
            profileSha256=self.profile_sha,
            endpoint=self.args.endpoint,
        )

        while queue or active:
            # 1. Reap finished workers
            finished_keys = []
            for key, info in active.items():
                rc = info["proc"].poll()
                if rc is not None:
                    finished_keys.append((key, rc, info))
            for key, rc, info in finished_keys:
                active.pop(key)
                info["logHandle"].close()
                cell = info["cell"]
                rp = cell["cellRoot"] / info["runId"] / "receipt.json"
                ok, reason = is_valid_terminal_receipt(rp, self.profile_sha)
                elapsed = round(time.time() - info["startedAt"], 1)
                if ok:
                    cell["status"] = {"state": "completed", "completedRunId": info["runId"], "attempts": cell["status"]["attempts"] + [{"runId": info["runId"], "valid": True, "reason": reason}]}
                    completed += 1
                    self.append_completed_feed(cell, info["runId"], rp)
                    self.emit("cell_completed", model=cell["model"], task=cell["task"], runId=info["runId"], rc=rc, elapsedSec=elapsed, completedFeed=str(self.completed_feed_path))
                else:
                    cell["status"]["attempts"].append({"runId": info["runId"], "valid": False, "reason": f"rc={rc};{reason}"})
                    if len(cell["status"]["attempts"]) <= self.args.max_retries and not self.stop_requested:
                        refreshed = inspect_cell_state(cell["cellRoot"], cell["baseRunId"], self.profile_sha)
                        cell["status"]["nextRunId"] = refreshed["nextRunId"]
                        cell["status"]["state"] = "needs_retry"
                        queue.append(cell)
                        self.emit("cell_requeued", model=cell["model"], task=cell["task"], runId=info["runId"], rc=rc, reason=reason, nextRunId=refreshed["nextRunId"], elapsedSec=elapsed)
                    else:
                        cell["status"]["state"] = "failed_exhausted"
                        failed += 1
                        self.emit("cell_failed_exhausted", model=cell["model"], task=cell["task"], runId=info["runId"], rc=rc, reason=reason, elapsedSec=elapsed)

            # 2. Hot-reload live concurrency overrides & check resource gate
            self.reload_runtime_control()
            res = check_system_resources(
                self.work_root, max_load=self.args.max_load, min_mem_gib=self.args.min_mem_gib, min_disk_gib=self.args.min_disk_gib
            )
            if not self.stop_requested and res["admit"] and queue and len(active) < self.current_max_active:
                active_by_model = Counter(info["cell"]["model"] for info in active.values())
                admitted_idx = None
                for i, cell in enumerate(queue):
                    m = cell["model"]
                    cap = self.current_per_model_caps.get(m, self.current_max_active)
                    if active_by_model[m] < cap:
                        admitted_idx = i
                        break
                if admitted_idx is not None:
                    cell = queue.pop(admitted_idx)
                    run_id = cell["status"]["nextRunId"]
                    argv = [
                        str(self.args.python),
                        str(self.work_root / "scripts/run_vals_smoke.py"),
                        "--execution-root", str(self.work_root),
                        "--profile", self.args.profile,
                        "--matrix", self.args.matrix,
                        "--results-namespace", self.args.results_namespace,
                        "--task", cell["task"],
                        "--model", cell["model"],
                        "--run-id", run_id,
                    ]
                    if self.args.keep_last_checkpoints is not None:
                        argv += ["--keep-last-checkpoints", str(self.args.keep_last_checkpoints)]
                    log_path = self.batch_dir / "logs" / f"{run_id}.log"
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    log_handle = log_path.open("a", encoding="utf-8")
                    proc = subprocess.Popen(argv, cwd=self.work_root, stdout=log_handle, stderr=subprocess.STDOUT, env=env)
                    cell["status"]["state"] = "running"
                    active[(cell["model"], cell["task"])] = {
                        "cell": cell, "runId": run_id, "proc": proc, "logHandle": log_handle, "startedAt": time.time(),
                    }
                    self.emit("cell_spawned", model=cell["model"], task=cell["task"], runId=run_id, pid=proc.pid, resources=res)
                    # Small stagger so containers/API bursts don't thundering-herd
                    time.sleep(self.args.stagger_seconds)
                    continue

            self.write_status(active, completed, failed, skipped, res)
            if self.stop_requested and not active:
                break
            time.sleep(self.args.poll_seconds)

        res = check_system_resources(
            self.work_root, max_load=self.args.max_load, min_mem_gib=self.args.min_mem_gib, min_disk_gib=self.args.min_disk_gib
        )
        self.write_status(active, completed, failed, skipped, res)
        self.emit("batch_finished", completed=completed, failedExhausted=failed, skippedAlreadyDone=skipped, stoppedEarly=self.stop_requested)
        return 0 if failed == 0 and not self.stop_requested else 1


def main():
    parser = argparse.ArgumentParser(description="120-task multi-model concurrent VALS v2 batch controller")
    parser.add_argument("--execution-root", required=True, type=Path)
    parser.add_argument("--batch-id", default="vals-120-v1")
    parser.add_argument("--profile", default="vals-aligned-v2.json")
    parser.add_argument("--matrix", default="rollout-matrix-120-v1.json")
    parser.add_argument("--results-namespace", default="results/vals-120-v1")
    parser.add_argument("--python", required=True, type=Path, help="Path to venv python interpreter")
    parser.add_argument("--endpoint", default="http://192.168.65.52:8001/v1")
    parser.add_argument("--models", nargs="+", default=None, help="Optional subset of models")
    parser.add_argument("--task-limit", type=int, default=None, help="Optional limit for pilot subset (e.g. 6)")
    parser.add_argument("--max-active", type=int, default=12)
    parser.add_argument("--per-model-caps", default="glm-5-3-flash=6,deepseek-v41-flash-1017=6,kimi-k3-1=3")
    parser.add_argument("--adopt-prior-vals", type=Path, default=None,
                        help="Path to prior verified VALS rows JSON (e.g. configs/g4-vals-all-rows-v7.json) to skip already-completed cells without re-running.")
    parser.add_argument("--keep-last-checkpoints", type=int, default=2)
    parser.add_argument("--max-retries", type=int, default=1, help="Retry attempts per cell (1 means original + up to 1 retry)")
    parser.add_argument("--max-load", type=float, default=64.0)
    parser.add_argument("--min-mem-gib", type=float, default=96.0)
    parser.add_argument("--min-disk-gib", type=float, default=50.0)
    parser.add_argument("--poll-seconds", type=float, default=5.0)
    parser.add_argument("--stagger-seconds", type=float, default=0.5)
    parser.add_argument("--execute", action="store_true", help="Actually spawn workers. Omit for dry-run preview.")
    args = parser.parse_args()
    raise SystemExit(Batch120Controller(args).run())


if __name__ == "__main__":
    main()
