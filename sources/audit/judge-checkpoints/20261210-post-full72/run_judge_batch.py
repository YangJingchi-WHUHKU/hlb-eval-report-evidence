"""Concurrent batch evaluator for AA 1.0 and VALS 1.1 prepared judge units.

Designed for reusable, high-throughput, resumable evaluation of arbitrary
prepared selections (both the frozen 72-unit rollout and future test batches).

Safety invariants:
- Never modifies original answer deliverables (pre/post SHA verified per unit).
- Skips already-completed units cleanly (`--resume`), and refuses to overwrite
  partial or complete scores unless inspected.
- Runs each unit in an isolated subprocess (avoiding global `LAB_ROOT` or
  `unittest.mock.patch` cross-thread collisions between AA and VALS).
- Writes structured progress, per-unit receipts, and live JSONL telemetry into
  the project directory (never `/tmp`).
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
from concurrent.futures import ThreadPoolExecutor, as_completed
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


def unit_state(unit: dict) -> tuple[str, Path]:
    """Return ('complete' | 'partial' | 'pending', receipt_path) for one prepared unit."""
    lab_root = Path(unit["labRoot"])
    receipt_path = lab_root / "evaluation-receipt.json"
    run_dir = lab_root / "results" / "judge-run"
    if receipt_path.is_file():
        try:
            rec = json.loads(receipt_path.read_text(encoding="utf-8"))
            if rec.get("scoreStatus") in ("complete", "incomplete_grading_errors"):
                return rec["scoreStatus"], receipt_path
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            return "partial", receipt_path
    if run_dir.is_dir() and any(run_dir.glob("scores*.json")):
        return "partial", receipt_path
    return "pending", receipt_path


def run_one_unit(
    unit: dict,
    *,
    python_bin: str,
    script_path: Path,
    inventory: str,
    task_root: str,
    output_root: str,
    profiles: str,
    allowed_source_roots: list[str],
    criterion_parallel: int,
    log_dir: Path,
    timeout_s: int,
    resume_partial_dual: bool = False,
) -> dict:
    fw, model, task = unit["identity"]
    identity_str = "|".join(unit["identity"])
    safe_name = f"{fw}__{model}__{task.replace('/', '__')}"
    unit_log = log_dir / f"{safe_name}.log"
    cmd = [
        python_bin,
        "-B",
        str(script_path),
        "--framework",
        fw,
        "--only",
        identity_str,
        "--inventory",
        inventory,
        "--task-root",
        task_root,
        "--output-root",
        output_root,
        "--profiles",
        profiles,
        "--parallel",
        str(criterion_parallel),
        "--execute",
        "--confirm-live",
    ]
    if resume_partial_dual and fw == "vals-v1.1":
        cmd.append("--resume-partial-dual")
    for src in allowed_source_roots:
        cmd.extend(["--allowed-source-root", src])

    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "scripts")
    env.setdefault("TMPDIR", str(ROOT / "runtime" / "judge-tmp"))
    Path(env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
    pandoc_dir = str(ROOT / "runtime" / "tools" / "pandoc-3.11" / "bin")
    if Path(pandoc_dir).is_dir() and pandoc_dir not in env.get("PATH", ""):
        env["PATH"] = f"{pandoc_dir}:{env.get('PATH', '')}"

    t0 = time.time()
    unit_log.parent.mkdir(parents=True, exist_ok=True)
    try:
        with unit_log.open("w", encoding="utf-8") as lf:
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
    state, receipt_path = unit_state(unit)
    result = {
        "identity": unit["identity"],
        "category": unit["category"],
        "rc": rc,
        "timedOut": timed_out,
        "elapsedSeconds": elapsed,
        "state": state,
        "logPath": str(unit_log),
        "receiptPath": str(receipt_path) if receipt_path.is_file() else None,
        "completedAt": datetime.now(timezone.utc).isoformat(),
    }
    if receipt_path.is_file():
        try:
            rec = json.loads(receipt_path.read_text(encoding="utf-8"))
            agg = rec.get("aggregation", {})
            result["scoreStatus"] = rec.get("scoreStatus")
            result["nGradingErrors"] = rec.get("nGradingErrors", 0)
            if fw == "aa-v1.0":
                result["allPass"] = agg.get("all_pass")
                result["criterionPassRate"] = (
                    agg["n_passed"] / agg["n_criteria"] if agg.get("n_criteria") else 0.0
                )
                result["nPassed"] = agg.get("n_passed")
                result["nCriteria"] = agg.get("n_criteria")
            else:
                result["dualAllPassRate"] = agg.get("dual_all_pass_rate")
                result["dualCriterionPass"] = agg.get("dual_criterion_pass")
                result["allPass"] = agg.get("all_pass")
                result["perJudge"] = {
                    jm: {
                        "nPassed": s.get("n_passed"),
                        "nCriteria": s.get("n_criteria"),
                        "allPass": s.get("all_pass"),
                        "nGradingErrors": s.get("n_grading_errors", 0),
                    }
                    for jm, s in agg.get("per_judge", {}).items()
                }
        except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
            result["receiptParseError"] = f"{type(exc).__name__}: {exc}"
    return result


def aggregate_all_scores(units: list[dict], summary_path: Path) -> dict:
    """Read every unit's evaluation-receipt.json and build full score tables."""
    rows = []
    by_fw_model: dict[tuple[str, str], list[dict]] = {}
    for unit in units:
        fw, model, task = unit["identity"]
        state, receipt_path = unit_state(unit)
        row = {
            "framework": fw,
            "model": model,
            "task": task,
            "category": unit["category"],
            "state": state,
            "receiptPath": str(receipt_path) if receipt_path.is_file() else None,
        }
        if receipt_path.is_file():
            rec = json.loads(receipt_path.read_text(encoding="utf-8"))
            agg = rec.get("aggregation", {})
            row["scoreStatus"] = rec.get("scoreStatus")
            row["nGradingErrors"] = rec.get("nGradingErrors", 0)
            row["postEvalDeliverableShaVerified"] = rec.get("postEvalDeliverableShaVerified")
            if fw == "aa-v1.0":
                nc = agg.get("n_criteria", 0)
                np_ = agg.get("n_passed", 0)
                row["nPassed"] = np_
                row["nCriteria"] = nc
                row["criterionPassRate"] = (np_ / nc) if nc else 0.0
                row["allPass"] = bool(agg.get("all_pass"))
                row["taskScore"] = 1.0 if agg.get("all_pass") else 0.0
                row["pandocVersion"] = agg.get("pandoc_version")
            else:
                row["dualCriterionPass"] = agg.get("dual_criterion_pass", 0.0)
                row["dualAllPassRate"] = agg.get("dual_all_pass_rate", 0.0)
                row["bothAllPass"] = bool(agg.get("all_pass"))
                row["taskScore"] = agg.get("dual_all_pass_rate", 0.0)
                row["perJudge"] = {}
                for jm, s in agg.get("per_judge", {}).items():
                    nc = s.get("n_criteria", 0)
                    np_ = s.get("n_passed", 0)
                    row["perJudge"][jm] = {
                        "nPassed": np_,
                        "nCriteria": nc,
                        "criterionPassRate": (np_ / nc) if nc else 0.0,
                        "allPass": bool(s.get("all_pass")),
                        "nGradingErrors": s.get("n_grading_errors", 0),
                        "pandocVersion": s.get("pandoc_version"),
                    }
        rows.append(row)
        by_fw_model.setdefault((fw, model), []).append(row)

    group_stats = []
    for (fw, model), group in sorted(by_fw_model.items()):
        complete = [r for r in group if r.get("scoreStatus") == "complete"]
        incomplete = [r for r in group if r.get("scoreStatus") == "incomplete_grading_errors"]
        scored = complete + incomplete
        n_total = len(group)
        if fw == "aa-v1.0":
            # Separate clean-graded vs including grading-error unit
            all_pass_clean = sum(1 for r in complete if r.get("allPass"))
            all_pass_all = sum(1 for r in scored if r.get("allPass"))
            tot_p = sum(r.get("nPassed", 0) for r in complete)
            tot_c = sum(r.get("nCriteria", 0) for r in complete)
            tot_p_all = sum(r.get("nPassed", 0) for r in scored)
            tot_c_all = sum(r.get("nCriteria", 0) for r in scored)
            mean_crit_clean = (
                sum(r.get("criterionPassRate", 0.0) for r in complete) / len(complete)
                if complete
                else 0.0
            )
            group_stats.append({
                "framework": fw,
                "model": model,
                "totalUnits": n_total,
                "completeUnits": len(complete),
                "incompleteErrorUnits": len(incomplete),
                "pendingUnits": n_total - len(scored),
                "categoryBUnits": sum(1 for r in group if r["category"] == "B"),
                "allPassCount": all_pass_all,
                "allPassRateOverTotal": all_pass_all / n_total if n_total else 0.0,
                "allPassRateOverComplete": all_pass_clean / len(complete) if complete else 0.0,
                "microCriterionPassClean": (tot_p / tot_c) if tot_c else 0.0,
                "microCriterionPassAll": (tot_p_all / tot_c_all) if tot_c_all else 0.0,
                "macroCriterionPassClean": mean_crit_clean,
                "totalPassedCriteriaAll": tot_p_all,
                "totalCriteriaAll": tot_c_all,
            })
        else:
            dual_ap_sum = sum(r.get("dualAllPassRate", 0.0) for r in complete)
            dual_crit_sum = sum(r.get("dualCriterionPass", 0.0) for r in complete)
            both_ap = sum(1 for r in complete if r.get("bothAllPass"))
            per_judge_agg = {}
            for jm in ("claude-sonnet-4-6", "gpt-5.5"):
                jm_rows = [r["perJudge"][jm] for r in complete if jm in r.get("perJudge", {})]
                if jm_rows:
                    jp = sum(x["nPassed"] for x in jm_rows)
                    jc = sum(x["nCriteria"] for x in jm_rows)
                    jap = sum(1 for x in jm_rows if x["allPass"])
                    per_judge_agg[jm] = {
                        "allPassCount": jap,
                        "allPassRate": jap / len(jm_rows),
                        "microCriterionPass": jp / jc if jc else 0.0,
                        "macroCriterionPass": sum(x["criterionPassRate"] for x in jm_rows) / len(jm_rows),
                        "nPassed": jp,
                        "nCriteria": jc,
                    }
            group_stats.append({
                "framework": fw,
                "model": model,
                "totalUnits": n_total,
                "completeUnits": len(complete),
                "incompleteErrorUnits": len(incomplete),
                "pendingUnits": n_total - len(scored),
                "dualAllPassRateOverTotal": dual_ap_sum / n_total if n_total else 0.0,
                "dualAllPassRateOverComplete": dual_ap_sum / len(complete) if complete else 0.0,
                "bothJudgesAllPassCount": both_ap,
                "macroDualCriterionPass": dual_crit_sum / len(complete) if complete else 0.0,
                "perJudge": per_judge_agg,
            })

    summary = {
        "schema": "judge-batch-scores-summary-v1",
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "totalUnits": len(rows),
        "completeUnits": sum(1 for r in rows if r.get("scoreStatus") == "complete"),
        "incompleteErrorUnits": sum(1 for r in rows if r.get("scoreStatus") == "incomplete_grading_errors"),
        "pendingUnits": sum(1 for r in rows if r["state"] == "pending"),
        "partialUnits": sum(1 for r in rows if r["state"] == "partial"),
        "byFrameworkModel": group_stats,
        "units": rows,
    }
    write_json(summary_path, summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Concurrent batch Judge runner for AA 1.0 and VALS 1.1")
    parser.add_argument("--selection", default="results/judge-v1/all-selection.json")
    parser.add_argument("--framework", choices=["aa-v1.0", "vals-v1.1", "all"], default="all")
    parser.add_argument("--model", default=None, help="Optional filter by evaluated model ID")
    parser.add_argument("--max-units", type=int, default=12, help="Max concurrent unit subprocesses (high unit-level concurrency paired with per-prefix serial GPT slot maximizes both speed and 98%+ cache hit)")
    parser.add_argument("--criterion-parallel", type=int, default=8, help="Per-unit criterion worker threads (Claude/Gemini use full threads; GPT-5.5 enforces LAB_OPENAI_PREFIX_MAX_INFLIGHT=1 per prefix)")
    parser.add_argument("--timeout", type=int, default=2400, help="Per-unit timeout in seconds")
    parser.add_argument("--inventory", default="audit/g4-artifact-inventory-v1.json")
    parser.add_argument("--task-root", default="datasets/harvey-initial-813305193c0c/tasks")
    parser.add_argument("--output-root", default="results/judge-v1")
    parser.add_argument("--profiles", default="configs/judge-profiles-v1.json")
    parser.add_argument(
        "--allowed-source-root",
        action="append",
        default=None,
        help="Allowed frozen rollout roots (repeatable)",
    )
    parser.add_argument("--run-name", default="batch-v1")
    parser.add_argument("--resume-partial-dual", action="store_true", help="Resume partial VALS dual units by reusing completed per-judge scores_<model>.json")
    parser.add_argument("--aggregate-only", action="store_true")
    parser.add_argument("--confirm-live", action="store_true", help="Explicitly confirm live paid judge calls")
    args = parser.parse_args()

    allowed_roots = args.allowed_source_root or [
        "/data/yangjingchi/harvey-lab-public-evaluation/rollout-execution-v1",
        "/data/yangjingchi/official-evals-g4/work/results/g4",
    ]
    selection = json.loads((ROOT / args.selection).read_text(encoding="utf-8"))
    units = [
        u
        for u in selection["units"]
        if (args.framework == "all" or u["identity"][0] == args.framework)
        and (args.model is None or u["identity"][1] == args.model)
    ]

    batch_dir = ROOT / args.output_root / "batches" / args.run_name
    log_dir = batch_dir / "unit-logs"
    events_path = batch_dir / "events.jsonl"
    summary_path = ROOT / "audit" / f"judge-scores-summary-{args.run_name}.json"

    if args.aggregate_only:
        summary = aggregate_all_scores(units, summary_path)
        print(json.dumps({k: v for k, v in summary.items() if k != "units"}, indent=2, ensure_ascii=False))
        return

    if not args.confirm_live:
        raise SystemExit("Refusing live batch judge calls without --confirm-live")

    pending = []
    skipped = []
    partial = []
    for u in units:
        st, _ = unit_state(u)
        if st in ("complete", "incomplete_grading_errors"):
            skipped.append((u["identity"], st))
        elif st == "partial":
            if args.resume_partial_dual and u["identity"][0] == "vals-v1.1":
                pending.append(u)
            else:
                partial.append(u["identity"])
        else:
            pending.append(u)

    print(
        json.dumps(
            {
                "runName": args.run_name,
                "selected": len(units),
                "alreadyDone": len(skipped),
                "partialBlocked": len(partial),
                "toRun": len(pending),
                "maxUnits": args.max_units,
                "criterionParallel": args.criterion_parallel,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    if partial:
        print("WARNING: partial units skipped (inspect manually):", partial, flush=True)

    # Interleave AA and VALS units so Gemini, Claude, and GPT-5.5 run simultaneously
    # without concentrating all concurrency onto a single provider endpoint.
    aa_pending = [u for u in pending if u["identity"][0] == "aa-v1.0"]
    vals_pending = [u for u in pending if u["identity"][0] == "vals-v1.1"]
    # Put B units first (0 API calls, instant completion), then interleave A units.
    aa_pending.sort(key=lambda u: (0 if u["category"] == "B" else 1, u["estimatedCriterionRequests"]))
    vals_pending.sort(key=lambda u: (0 if u["category"] == "B" else 1, u["estimatedCriterionRequests"]))
    ordered: list[dict] = []
    for i in range(max(len(aa_pending), len(vals_pending))):
        if i < len(aa_pending):
            ordered.append(aa_pending[i])
        if i < len(vals_pending):
            ordered.append(vals_pending[i])

    script_path = ROOT / "scripts" / "judge_lab_outputs.py"
    python_bin = sys.executable
    lock = threading.Lock()
    events_path.parent.mkdir(parents=True, exist_ok=True)

    completed_count = 0
    failed_count = 0
    t_start = time.time()

    with ThreadPoolExecutor(max_workers=max(args.max_units, 1)) as pool:
        futures = {
            pool.submit(
                run_one_unit,
                u,
                python_bin=python_bin,
                script_path=script_path,
                inventory=args.inventory,
                task_root=args.task_root,
                output_root=args.output_root,
                profiles=args.profiles,
                allowed_source_roots=allowed_roots,
                criterion_parallel=args.criterion_parallel,
                log_dir=log_dir,
                timeout_s=args.timeout,
                resume_partial_dual=args.resume_partial_dual,
            ): u
            for u in ordered
        }
        for fut in as_completed(futures):
            res = fut.result()
            with lock:
                completed_count += 1
                if res["rc"] != 0:
                    failed_count += 1
                with events_path.open("a", encoding="utf-8") as ef:
                    ef.write(json.dumps(res, ensure_ascii=False) + "\n")
                    ef.flush()
                elapsed_all = round(time.time() - t_start, 1)
                print(
                    f"[{completed_count}/{len(ordered)} | {elapsed_all}s] "
                    f"{'|'.join(res['identity'])} rc={res['rc']} state={res['state']} "
                    f"elapsed={res['elapsedSeconds']}s err={res.get('nGradingErrors', '-')}",
                    flush=True,
                )

    summary = aggregate_all_scores(units, summary_path)
    write_json(
        batch_dir / "batch-receipt.json",
        {
            "schema": "judge-batch-receipt-v1",
            "runName": args.run_name,
            "completedAt": datetime.now(timezone.utc).isoformat(),
            "elapsedSeconds": round(time.time() - t_start, 2),
            "attempted": len(ordered),
            "failedSubprocesses": failed_count,
            "summaryPath": str(summary_path),
            "summarySha256": sha256(summary_path),
            "completeUnits": summary["completeUnits"],
            "incompleteErrorUnits": summary["incompleteErrorUnits"],
            "pendingUnits": summary["pendingUnits"],
            "partialUnits": summary["partialUnits"],
        },
    )
    print("BATCH_SUMMARY:", json.dumps({k: v for k, v in summary.items() if k != "units"}, indent=2, ensure_ascii=False))
    if failed_count:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
