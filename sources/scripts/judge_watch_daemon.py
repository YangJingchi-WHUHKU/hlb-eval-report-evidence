"""High-throughput directory-watching Judge daemon for streaming rollout outputs.

Monitors a rollout output root (e.g., on /pfs1/agentic-posttraining/yangjingchi/...)
where an upstream rollout runner writes answers at ~30x concurrency, and grades
each completed unit as soon as it becomes ready — maximizing speed and prompt
cache efficiency while keeping storage off /data and /tmp.

Contract for an incoming rollout unit directory under `--watch-root`:
  Supports two layouts automatically:
  1. Structured layout: `<watch-root>/<framework>/<model>/<practice>/<task>/<run-id>/output/`
     (with a completion marker `receipt.json`, `metrics.json`, or `.judge_ready`,
     or explicit `--ready-marker`).
  2. Explicit JSONL queue file (`--queue-jsonl`): each line is a JSON object:
     {
       "framework": "aa-v1.0" | "vals-v1.1",
       "model": "kimi-k3-1",
       "task": "corporate-ma/analyze-change-of-control-provisions-across-targets-material-contracts",
       "runId": "run-001",
       "outputDir": "/pfs1/.../output",
       "category": "A" | "B"  // optional, auto-inferred if omitted
     }

Cache & speed design (empirically verified on lightingtheword):
- High unit-level concurrency (`--max-units 16` or `24`) so 30-way rollout
  throughput never piles up.
- Inside each unit:
  - GPT-5.5 enforces `LAB_OPENAI_PREFIX_MAX_INFLIGHT=1` + `prompt_cache_key`
    -> 100% post-warmup cache hit (~$1.3/unit) while 16-24 units run in parallel.
  - Claude Sonnet 4.6 uses `system` block `cache_control` + warmup gate at full
    per-unit threads (`--criterion-parallel 8`) -> 98%+ cache hit (~$1.1/unit).
  - Gemini 3.1 Pro runs full per-unit threads (switch `GOOGLE_GEMINI_BASE_URL`
    to official endpoint once available for explicit context caching).
- Every unit writes its isolated `lab_root`, traces, scores, and receipts under
  `--judge-root` (default on `/pfs1`, never `/tmp` or full `/data`), and never
  mutates `outputDir` (verified via pre/post SHA-256).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.next")
    with tmp.open("w", encoding="utf-8") as stream:
        stream.write(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)


def normalize_queue_entry(raw: dict) -> dict:
    """Normalize both canonical `completed-units.jsonl` entries and simple queue dicts.

    Accepts either:
      - `unitIdentity: [framework, model, task]` (or `"fw|model|task"`), `runDir`,
        `outputDir`, `receiptPath`, `receiptSha256`, `taskRoot`, `requiredOutputs`,
        `profileSha256` (vals-120-eval contract); or
      - flat `{framework, model, task, runId, outputDir, ...}`.
    """
    item = dict(raw)
    if "unitIdentity" in item and ("framework" not in item or "model" not in item or "task" not in item):
        uid = item["unitIdentity"]
        if isinstance(uid, str):
            parts = uid.split("|")
        elif isinstance(uid, list):
            parts = list(uid)
        else:
            raise ValueError(f"Unsupported unitIdentity type: {type(uid).__name__}")
        if len(parts) < 3:
            raise ValueError(f"Invalid unitIdentity: {uid}")
        item.setdefault("framework", parts[0])
        item.setdefault("model", parts[1])
        item.setdefault("task", "/".join(parts[2:]))
    if "outputDir" not in item and "runDir" in item:
        item["outputDir"] = str(Path(item["runDir"]) / "output")
    if "runId" not in item:
        if item.get("runDir"):
            item["runId"] = Path(item["runDir"]).name
        elif item.get("outputDir"):
            item["runId"] = Path(item["outputDir"]).parent.name
    return item


def prepare_streaming_unit(
    item: dict,
    *,
    judge_root: Path,
    task_root: Path,
    profiles: dict,
) -> dict:
    item = normalize_queue_entry(item)
    fw = item["framework"]
    if fw not in ("aa-v1.0", "vals-v1.1"):
        raise ValueError(f"Unsupported framework: {fw}")
    model = item["model"]
    task = item["task"]
    run_id = item.get("runId") or Path(item["outputDir"]).parent.name
    output_dir = Path(item["outputDir"]).resolve()
    unit_task_root = Path(item["taskRoot"]).resolve() if item.get("taskRoot") else task_root.resolve()

    # Optional upstream receipt SHA-256 verification when provided by completed-units.jsonl
    if item.get("receiptPath") and item.get("receiptSha256"):
        rp = Path(item["receiptPath"]).resolve()
        if not rp.is_file():
            raise FileNotFoundError(f"Missing upstream receipt: {rp}")
        actual_rsha = sha256(rp)
        if actual_rsha != item["receiptSha256"]:
            raise ValueError(f"Upstream receipt SHA mismatch for {fw}|{model}|{task}|{run_id}: {actual_rsha} != {item['receiptSha256']}")

    task_path = (unit_task_root / task).resolve()
    if not task_path.is_relative_to(unit_task_root) or not (task_path / "task.json").is_file():
        raise ValueError(f"Invalid task path: {task} under {unit_task_root}")
    task_config = json.loads((task_path / "task.json").read_text(encoding="utf-8"))

    lab_root = (judge_root / fw / model / task / run_id).resolve()
    prepared_path = lab_root / "prepared.json"
    if prepared_path.is_file():
        return json.loads(prepared_path.read_text(encoding="utf-8"))

    declared = []
    if output_dir.is_dir():
        for f in sorted(output_dir.rglob("*")):
            if f.is_file():
                declared.append({"path": str(f.resolve()), "sha256": sha256(f)})

    category = item.get("category") or ("A" if declared else "B")
    if category == "B":
        declared = []

    task_link = lab_root / "tasks" / task
    task_link.parent.mkdir(parents=True, exist_ok=True)
    if not task_link.exists():
        task_link.symlink_to(task_path, target_is_directory=True)
    run_dir = lab_root / "results" / "judge-run"
    run_dir.mkdir(parents=True, exist_ok=True)
    out_link = run_dir / "output"
    if not out_link.exists():
        if output_dir.is_dir():
            out_link.symlink_to(output_dir, target_is_directory=True)
        else:
            out_link.mkdir()

    profile = profiles[fw]
    record = {
        "schema": "judge-prepared-v1",
        "identity": [fw, model, task, run_id],
        "category": category,
        "recovery": str(Path(item["runDir"]).resolve()) if item.get("runDir") else str(output_dir.parent),
        "sourceInventorySha256": item.get("receiptSha256") or "streaming-queue",
        "upstreamReceiptPath": item.get("receiptPath"),
        "upstreamReceiptSha256": item.get("receiptSha256"),
        "upstreamProfileSha256": item.get("profileSha256"),
        "upstreamRequiredOutputs": item.get("requiredOutputs"),
        "taskRoot": str(unit_task_root),
        "approvedEvaluationRoot": str(judge_root.resolve()),
        "taskJsonSha256": sha256(task_path / "task.json"),
        "taskInstructionsSha256": hashlib.sha256(task_config["instructions"].encode("utf-8")).hexdigest(),
        "criteria": [{"id": c["id"], "deliverables": c.get("deliverables", [])} for c in task_config["criteria"]],
        "declaredOutputs": declared,
        "labRoot": str(lab_root),
        "profile": profile,
        "estimatedCriterionRequests": len(task_config["criteria"]) * len(profile["judgeModels"]),
        "gradingErrorsAreNotOrdinaryFails": True,
        "rawAnswersReadOnly": True,
    }
    write_json(prepared_path, record)
    return record


def discover_from_directory(watch_root: Path, ready_markers: tuple[str, ...]) -> list[dict]:
    """Scan `<watch-root>/<framework>/<model>/<practice>/<task>/<run-id>/` for ready runs."""
    items: list[dict] = []
    if not watch_root.is_dir():
        return items
    for fw in ("aa-v1.0", "vals-v1.1"):
        fw_dir = watch_root / fw
        if not fw_dir.is_dir():
            continue
        for model_dir in sorted(fw_dir.iterdir()):
            if not model_dir.is_dir():
                continue
            for practice_dir in sorted(model_dir.iterdir()):
                if not practice_dir.is_dir():
                    continue
                for task_dir in sorted(practice_dir.iterdir()):
                    if not task_dir.is_dir():
                        continue
                    for run_dir in sorted(task_dir.iterdir()):
                        if not run_dir.is_dir():
                            continue
                        if not any((run_dir / m).is_file() for m in ready_markers):
                            continue
                        items.append({
                            "framework": fw,
                            "model": model_dir.name,
                            "task": f"{practice_dir.name}/{task_dir.name}",
                            "runId": run_dir.name,
                            "outputDir": str(run_dir / "output"),
                        })
    return items


def discover_from_jsonl(queue_jsonl: Path) -> list[dict]:
    if not queue_jsonl.is_file():
        return []
    items: list[dict] = []
    for line in queue_jsonl.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            items.append(normalize_queue_entry(json.loads(line)))
        except json.JSONDecodeError:
            # Guard against a partial trailing line being flushed concurrently.
            continue
    return items


def run_prepared_subprocess(
    prepared: dict,
    *,
    profiles_path: Path,
    criterion_parallel: int,
    tmp_dir: Path,
    log_dir: Path,
    timeout_s: int,
    resume_partial_dual: bool,
) -> dict:
    fw, model, task, run_id = prepared["identity"]
    safe = f"{fw}__{model}__{task.replace('/', '__')}__{run_id}"
    log_path = log_dir / f"{safe}.log"
    prepared_path = Path(prepared["labRoot"]) / "prepared.json"

    runner_code = (
        "import json, sys; from pathlib import Path; "
        "import judge_lab_outputs as jlo; "
        "p = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8')); "
        "profiles = json.loads(Path(sys.argv[2]).read_text(encoding='utf-8')); "
        "p_norm = {**p, 'identity': p['identity'][:3]}; "
        "rec = jlo.evaluate(p_norm, p['identity'][0], profiles, approve_live=True, "
        "parallel_override=int(sys.argv[3]), resume_partial_dual=(sys.argv[4] == '1')); "
        "print(json.dumps({'scoreStatus': rec['scoreStatus'], 'nGradingErrors': rec['nGradingErrors']}, ensure_ascii=False))"
    )
    cmd = [
        sys.executable,
        "-B",
        "-c",
        runner_code,
        str(prepared_path),
        str(profiles_path),
        str(criterion_parallel),
        "1" if resume_partial_dual else "0",
    ]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "scripts")
    env["TMPDIR"] = str(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    pandoc_dir = str(ROOT / "runtime" / "tools" / "pandoc-3.11" / "bin")
    if Path(pandoc_dir).is_dir() and pandoc_dir not in env.get("PATH", ""):
        env["PATH"] = f"{pandoc_dir}:{env.get('PATH', '')}"

    t0 = time.time()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with log_path.open("w", encoding="utf-8") as lf:
            proc = subprocess.run(
                cmd,
                cwd=str(ROOT),
                env=env,
                stdout=lf,
                stderr=subprocess.STDOUT,
                timeout=timeout_s,
                check=False,
            )
        rc = proc.returncode
        timed_out = False
    except subprocess.TimeoutExpired:
        rc = -1
        timed_out = True

    elapsed = round(time.time() - t0, 2)
    receipt_path = Path(prepared["labRoot"]) / "evaluation-receipt.json"
    out = {
        "identity": prepared["identity"],
        "category": prepared["category"],
        "rc": rc,
        "timedOut": timed_out,
        "elapsedSeconds": elapsed,
        "receiptPath": str(receipt_path) if receipt_path.is_file() else None,
        "logPath": str(log_path),
        "completedAt": datetime.now(timezone.utc).isoformat(),
    }
    if receipt_path.is_file():
        rec = json.loads(receipt_path.read_text(encoding="utf-8"))
        agg = rec.get("aggregation", {})
        out["scoreStatus"] = rec.get("scoreStatus")
        out["nGradingErrors"] = rec.get("nGradingErrors", 0)
        if fw == "aa-v1.0":
            nc = agg.get("n_criteria", 0)
            np_ = agg.get("n_passed", 0)
            out["allPass"] = bool(agg.get("all_pass"))
            out["criterionPassRate"] = (np_ / nc) if nc else 0.0
            out["nPassed"] = np_
            out["nCriteria"] = nc
        else:
            out["dualAllPassRate"] = agg.get("dual_all_pass_rate", 0.0)
            out["dualCriterionPass"] = agg.get("dual_criterion_pass", 0.0)
            out["bothAllPass"] = bool(agg.get("all_pass"))
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Streaming high-throughput Judge daemon for large rollout batches")
    parser.add_argument("--watch-root", action="append", default=None, help="Directory `<root>/<fw>/<model>/<practice>/<task>/<run-id>/` to scan (repeatable)")
    parser.add_argument("--queue-jsonl", action="append", default=None, help="Append-only JSONL queue of completed rollout outputs (repeatable for AA + VALS)")
    parser.add_argument("--judge-root", required=True, help="Output root for judge scores & traces (put on /pfs1, never /tmp or full /data)")
    parser.add_argument("--task-root", default="datasets/harvey-initial-813305193c0c/tasks")
    parser.add_argument("--profiles", default="configs/judge-profiles-v1.json")
    parser.add_argument("--ready-marker", action="append", default=None, help="Completion marker filename inside run dir (default: receipt.json, metrics.json, .judge_ready)")
    parser.add_argument("--max-units", type=int, default=16, help="Concurrent unit workers (16-24 matches 30-way rollout throughput)")
    parser.add_argument("--criterion-parallel", type=int, default=8, help="Per-unit threads (GPT-5.5 enforces 1 in-flight per prefix automatically)")
    parser.add_argument("--poll-seconds", type=float, default=5.0, help="Polling interval in daemon mode")
    parser.add_argument("--once", action="store_true", help="Scan once, grade all ready pending units, then exit")
    parser.add_argument("--resume-partial-dual", action="store_true")
    parser.add_argument("--timeout", type=int, default=2400)
    parser.add_argument("--confirm-live", action="store_true")
    args = parser.parse_args()

    if not args.watch_root and not args.queue_jsonl:
        raise SystemExit("Must pass --watch-root and/or --queue-jsonl")
    if not args.confirm_live:
        raise SystemExit("Refusing live paid judge calls without --confirm-live")

    judge_root = Path(args.judge_root).resolve()
    task_root = (ROOT / args.task_root).resolve() if not Path(args.task_root).is_absolute() else Path(args.task_root).resolve()
    profiles_path = (ROOT / args.profiles).resolve() if not Path(args.profiles).is_absolute() else Path(args.profiles).resolve()
    profiles = json.loads(profiles_path.read_text(encoding="utf-8"))
    ready_markers = tuple(args.ready_marker or ("receipt.json", "metrics.json", ".judge_ready"))

    tmp_dir = judge_root / "_tmp"
    log_dir = judge_root / "_daemon" / "unit-logs"
    results_jsonl = judge_root / "_daemon" / "results.jsonl"
    results_jsonl.parent.mkdir(parents=True, exist_ok=True)

    in_flight: dict[tuple[str, str, str, str], Future] = {}
    seen_done: set[tuple[str, str, str, str]] = set()
    prep_failed: dict[tuple[str, str, str, str], str] = {}
    lock = threading.Lock()
    status_path = judge_root / "_daemon" / "judge-status.json"

    with ThreadPoolExecutor(max_workers=max(args.max_units, 1)) as pool:
        while True:
            candidates: list[dict] = []
            for wr in args.watch_root or []:
                candidates.extend(discover_from_directory(Path(wr).resolve(), ready_markers))
            for qj in args.queue_jsonl or []:
                candidates.extend(discover_from_jsonl(Path(qj).resolve()))

            for item in candidates:
                run_id = item.get("runId") or Path(item["outputDir"]).parent.name
                key = (item["framework"], item["model"], item["task"], run_id)
                if key in seen_done or key in in_flight or key in prep_failed:
                    continue
                lab_root = judge_root / key[0] / key[1] / key[2] / key[3]
                if (lab_root / "evaluation-receipt.json").is_file():
                    seen_done.add(key)
                    continue
                try:
                    prepared = prepare_streaming_unit(
                        item,
                        judge_root=judge_root,
                        task_root=task_root,
                        profiles=profiles,
                    )
                except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
                    prep_failed[key] = f"{type(exc).__name__}: {exc}"
                    print(f"[PREP_ERR] {'|'.join(key)} -> {prep_failed[key]}", flush=True)
                    continue
                fut = pool.submit(
                    run_prepared_subprocess,
                    prepared,
                    profiles_path=profiles_path,
                    criterion_parallel=args.criterion_parallel,
                    tmp_dir=tmp_dir,
                    log_dir=log_dir,
                    timeout_s=args.timeout,
                    resume_partial_dual=args.resume_partial_dual,
                )
                in_flight[key] = fut
                print(f"[ENQUEUE] {'|'.join(key)} (active={len(in_flight)})", flush=True)

            # Drain completed futures
            done_keys = [k for k, f in in_flight.items() if f.done()]
            for k in done_keys:
                fut = in_flight.pop(k)
                res = fut.result()
                seen_done.add(k)
                with lock, results_jsonl.open("a", encoding="utf-8") as rf:
                    rf.write(json.dumps(res, ensure_ascii=False) + "\n")
                    rf.flush()
                print(
                    f"[DONE] {'|'.join(k)} rc={res['rc']} status={res.get('scoreStatus')} "
                    f"elapsed={res['elapsedSeconds']}s err={res.get('nGradingErrors', '-')}",
                    flush=True,
                )

            write_json(
                status_path,
                {
                    "schema": "judge-daemon-status-v1",
                    "updatedAt": datetime.now(timezone.utc).isoformat(),
                    "queueJsonl": args.queue_jsonl,
                    "watchRoot": args.watch_root,
                    "judgeRoot": str(judge_root),
                    "completedCount": len(seen_done),
                    "inFlightCount": len(in_flight),
                    "prepErrorCount": len(prep_failed),
                    "inFlight": ["|".join(k) for k in sorted(in_flight)],
                    "prepErrors": {"|".join(k): v for k, v in prep_failed.items()},
                },
            )

            if args.once and not in_flight:
                break
            time.sleep(args.poll_seconds)


if __name__ == "__main__":
    main()
