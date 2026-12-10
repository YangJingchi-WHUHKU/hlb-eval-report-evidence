import argparse
import copy
import dataclasses
import enum
import hashlib
import json
import os
import threading
from contextlib import contextmanager
from importlib import metadata
from pathlib import Path
from unittest.mock import patch

from lab_core.evaluation.judge import PROMPTS_DIR

ROOT = Path(__file__).resolve().parents[1]
AA_CONTEXT = ROOT / "configs/judge_prompts/aa-rubric-context-v1.txt"
AA_CRITERION = ROOT / "configs/judge_prompts/aa-rubric-criterion-v1.txt"


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.next")
    with temporary.open("w", encoding="utf-8") as stream:
        stream.write(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def clean(value):
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items() if k.lower() not in {"authorization", "api_key", "apikey", "access_token"}}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, enum.Enum):
        return clean(value.value)
    if hasattr(value, "model_dump"):
        return clean(value.model_dump(mode="json"))
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return clean(dataclasses.asdict(value))
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    raise TypeError(f"Unserializable observation: {type(value).__name__}")


class RecordingJudge:
    def __init__(self, delegate, trace_dir, task_config=None, aa_profile=None, request_overrides=None):
        self.delegate = delegate
        self.model = delegate.model
        self.trace_dir = Path(trace_dir)
        self.task_config = task_config or {}
        self.aa_profile = aa_profile
        self.request_overrides = request_overrides or {}
        self.events = []
        self.index = 0
        self._lock = threading.Lock()
        self._warmup_lock = threading.Lock()
        self._warmup_events = {}
        self._prefix_semaphores = {}
        self._jsonl_path = self.trace_dir / "observations.jsonl"
        if delegate.provider == "anthropic":
            self._record_anthropic()
        elif delegate.provider == "google":
            self._record_google()
        elif delegate.provider == "openai":
            self._record_openai()

    @contextmanager
    def _prefix_concurrency_slot(self, key, max_inflight):
        if key is None or max_inflight <= 0:
            yield
            return
        with self._warmup_lock:
            sem = self._prefix_semaphores.get(key)
            if sem is None:
                sem = threading.Semaphore(max_inflight)
                self._prefix_semaphores[key] = sem
        with sem:
            yield

    def _prefix_key(self, text):
        if not isinstance(text, str):
            return None
        for marker in ("\n\n## Criterion\n", "\n\n<criterion>\n"):
            if marker in text:
                prefix = text.split(marker, 1)[0]
                return hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:16]
        return None

    @contextmanager
    def _cache_warmup_gate(self, key):
        if key is None or os.environ.get("LAB_CACHE_WARMUP", "1") == "0":
            yield
            return
        with self._warmup_lock:
            existing = self._warmup_events.get(key)
            if existing is None:
                gate = threading.Event()
                self._warmup_events[key] = gate
                is_leader = True
            else:
                gate = existing
                is_leader = False
        if is_leader:
            try:
                yield
            finally:
                gate.set()
        else:
            gate.wait(timeout=180.0)
            yield

    def _append_jsonl(self, record):
        self._jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        with self._jsonl_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            stream.flush()

    def flush(self):
        with self._lock:
            if self.events:
                write_json(self.trace_dir / "observations.json", self.events)

    def evaluate(self, prompt_template, variables, temperature=0.0, _retries=2):
        return self.delegate.evaluate(prompt_template, variables, temperature=temperature, _retries=_retries)

    def evaluate_from_file(self, prompt_name, variables):
        if self.aa_profile:
            prompt = (
                AA_CONTEXT.read_text(encoding="utf-8").format(
                    task_title=self.task_config["title"],
                    task_instructions=self.task_config["instructions"],
                    agent_output=variables["agent_output"],
                )
                + "\n\n"
                + AA_CRITERION.read_text(encoding="utf-8").format(
                    criterion_title=variables["criterion_title"],
                    match_criteria=variables["match_criteria"],
                )
            )
            # Escape braces so Judge.evaluate's prompt_template.format(**variables)
            # preserves literal braces inside task instructions, deliverables, or criteria.
            escaped = prompt.replace("{", "{{").replace("}", "}}")
            return self.delegate.evaluate(escaped, {})
        prompt_path = PROMPTS_DIR / f"{prompt_name}.txt"
        template = prompt_path.read_text(encoding="utf-8")
        return self.delegate.evaluate(template, variables)

    @contextmanager
    def _call(self, request):
        with self._lock:
            self.index += 1
            item = {"sequence": self.index, "model": self.model, "request": clean(request), "requestCapture": "native-sdk-kwargs; structured-sdk-response, not transport-wire-claim"}
            self.events.append(item)
            if len(self.events) <= 25:
                write_json(self.trace_dir / "observations.json", self.events)
        try:
            yield item
        except Exception as error:
            self._error(item, error)
            raise

    def _response(self, item, response):
        cleaned = clean(response)
        with self._lock:
            item["response"] = cleaned
            item["ok"] = True
            self._append_jsonl(item)
            if len(self.events) <= 25:
                write_json(self.trace_dir / "observations.json", self.events)
        return response

    def _error(self, item, error):
        err = {"type": type(error).__name__, "message": str(error)}
        with self._lock:
            item["error"] = err
            item["ok"] = False
            self._append_jsonl(item)
            if len(self.events) <= 25:
                write_json(self.trace_dir / "observations.json", self.events)

    def _record_google(self):
        original = self.delegate.client.models.generate_content
        def recording(model, contents, config):
            with self._cache_warmup_gate(self._prefix_key(contents)), self._call({"model": model, "contents": contents, "config": config}) as item:
                return self._response(item, original(model=model, contents=contents, config=config))
        self.delegate.client.models.generate_content = recording

    def _record_openai(self):
        original = self.delegate.client.responses.create
        max_inflight = int(os.environ.get("LAB_OPENAI_PREFIX_MAX_INFLIGHT", "1"))
        def recording(**kwargs):
            kwargs = {**kwargs, **self.request_overrides}
            key = self._prefix_key(kwargs.get("input"))
            if key and os.environ.get("LAB_OPENAI_PROMPT_CACHE_KEY", "1") != "0" and "prompt_cache_key" not in kwargs:
                kwargs["prompt_cache_key"] = f"hlab-{key}"
            # Empirically verified on lightingtheword/OpenAI Responses API:
            # concurrent in-flight requests for the same prefix overflow to cold
            # nodes (44-62% hit at 2-8x), whereas 1 in-flight per prefix with
            # prompt_cache_key achieves 100% cache hit while 6+ units run in parallel.
            with self._prefix_concurrency_slot(key, max_inflight), self._cache_warmup_gate(key), self._call(kwargs) as item:
                return self._response(item, original(**kwargs))
        self.delegate.client.responses.create = recording

    def _record_anthropic(self):
        original = self.delegate.client.messages.stream
        def recording(**kwargs):
            # Preserve exact prompt text while placing the stable prefix
            # (task description + agent output before "## Criterion") in a cached
            # system block (or disabled via LAB_ANTHROPIC_PROMPT_CACHE=0).
            # Empirically verified on Bedrock/lightingtheword: system-level
            # cache_control achieves ~100% cache_read hits across criteria, whereas
            # same-message 2-block user cache_control incurs repeated 1.25x
            # cache_creation charges when the second block changes.
            messages = kwargs.get("messages")
            prefix_key = None
            cache_mode = os.environ.get("LAB_ANTHROPIC_PROMPT_CACHE", "system")
            if (
                cache_mode != "0"
                and isinstance(messages, list)
                and len(messages) == 1
                and isinstance(messages[0], dict)
                and isinstance(messages[0].get("content"), str)
                and "\n\n## Criterion\n" in messages[0]["content"]
                and "system" not in kwargs
            ):
                prefix, suffix = messages[0]["content"].split("\n\n## Criterion\n", 1)
                prefix_key = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:16]
                if cache_mode == "user":
                    kwargs = {
                        **kwargs,
                        "messages": [{
                            "role": messages[0]["role"],
                            "content": [
                                {"type": "text", "text": prefix, "cache_control": {"type": "ephemeral"}},
                                {"type": "text", "text": "\n\n## Criterion\n" + suffix},
                            ],
                        }],
                    }
                else:
                    kwargs = {
                        **kwargs,
                        "system": [{"type": "text", "text": prefix, "cache_control": {"type": "ephemeral"}}],
                        "messages": [{
                            "role": messages[0]["role"],
                            "content": "## Criterion\n" + suffix,
                        }],
                    }
            @contextmanager
            def active():
                with self._cache_warmup_gate(prefix_key), self._call(kwargs) as item, original(**kwargs) as stream:
                    class Recorder:
                        def get_final_message(_recorder):
                            return self._response(item, stream.get_final_message())
                    yield Recorder()
            return active()
        self.delegate.client.messages.stream = recording


def prepare(unit, source_root, output_root, task_root, profile):
    framework, model, task = unit["unitIdentity"]
    task_path = (task_root / task).resolve()
    if not task_path.is_relative_to(task_root.resolve()) or not (task_path / "task.json").is_file():
        raise ValueError(f"Invalid task source: {task}")
    task_config = json.loads((task_path / "task.json").read_text())
    recovery = unit["details"]["recovery"]
    source = Path(recovery).resolve() if recovery else None
    if source and not any(source.is_relative_to(Path(p).resolve()) for p in source_root):
        raise ValueError(f"Unapproved source root: {source}")
    outputs = source / "output" if source else None
    delivery = unit["details"]["requiredDelivery"]
    if unit["category"] == "B":
        if delivery.get("presentCount") != 0 or "files" in delivery:
            raise ValueError("Unexpected canonical B delivery state")
        expected = []
    else:
        expected = copy.deepcopy(delivery["files"])
        if not isinstance(expected, list) or not expected:
            raise ValueError("Canonical A unit must declare at least one output")
    if unit["category"] == "A":
        if not outputs.is_dir():
            raise ValueError(f"Missing canonical output: {outputs}")
        for item in expected:
            path = Path(item["path"]).resolve()
            if not path.is_relative_to(outputs.resolve()) or not path.is_file():
                raise ValueError(f"Invalid declared output: {path}")
            item["path"] = str(path)
            item["sha256"] = sha256(path)
    label = f"{framework}|{model}|{task}"
    lab_root = output_root / framework / model / task
    if lab_root.exists():
        prior = json.loads((lab_root / "prepared.json").read_text())
        if prior["sourceInventorySha256"] != unit["sourceInventorySha256"] or prior["recovery"] != recovery:
            raise FileExistsError(f"Conflicting prepared evaluation: {label}")
        return prior
    task_link = lab_root / "tasks" / task
    task_link.parent.mkdir(parents=True, exist_ok=True)
    task_link.symlink_to(task_path, target_is_directory=True)
    run_dir = lab_root / "results" / "judge-run"
    run_dir.mkdir(parents=True)
    if outputs:
        (run_dir / "output").symlink_to(outputs, target_is_directory=True)
    else:
        (run_dir / "output").mkdir()
    record = {
        "schema": "judge-prepared-v1",
        "identity": unit["unitIdentity"],
        "category": unit["category"],
        "recovery": recovery,
        "sourceInventorySha256": unit["sourceInventorySha256"],
        "taskRoot": str(task_root.resolve()),
        "approvedEvaluationRoot": str(output_root.resolve()),
        "taskJsonSha256": sha256(task_path / "task.json"),
        "taskInstructionsSha256": hashlib.sha256(task_config["instructions"].encode()).hexdigest(),
        "criteria": [{"id": c["id"], "deliverables": c.get("deliverables", [])} for c in task_config["criteria"]],
        "declaredOutputs": expected,
        "labRoot": str(lab_root),
        "profile": profile,
        "estimatedCriterionRequests": len(task_config["criteria"]) * len(profile["judgeModels"]),
        "gradingErrorsAreNotOrdinaryFails": True,
        "rawAnswersReadOnly": True,
    }
    write_json(lab_root / "prepared.json", record)
    return record


def evaluate(prepared, framework, profiles, approve_live=False, parallel_override=None, resume_partial_dual=False):
    from datetime import datetime, timezone

    from lab_core.evaluation import run_eval, scoring

    if metadata.version("lab-core") != "1.4.0":
        raise ValueError("Wrong lab-core installation")
    if not approve_live:
        raise ValueError("Refusing live judge calls without explicit pilot approval")
    profile = profiles[framework]
    lab_root = Path(prepared["labRoot"]).resolve()
    approved_root = Path(prepared["approvedEvaluationRoot"]).resolve()
    task = "/".join(prepared["identity"][2:])
    task_dir = (lab_root / "tasks" / task).resolve()
    if not lab_root.is_relative_to(approved_root) or not task_dir.is_relative_to(Path(prepared["taskRoot"]).resolve()):
        raise ValueError("Refusing evaluation outside the approved evaluation root or task root")
    run_dir = lab_root / "results/judge-run"
    existing_scores = sorted(p.name for p in run_dir.glob("scores*.json"))
    if existing_scores:
        can_resume = (
            resume_partial_dual
            and framework == "vals-v1.1"
            and "scores_dual.json" not in existing_scores
            and "scores.json" not in existing_scores
        )
        if not can_resume:
            raise FileExistsError("This evaluation has scores already; inspect before any re-grade")
    task_config_path = task_dir / "task.json"
    if sha256(task_config_path) != prepared["taskJsonSha256"]:
        raise ValueError("Task definition changed after preparation")
    if prepared["category"] == "B" and prepared["declaredOutputs"]:
        raise ValueError("B inputs must remain empty-output scoring")
    for item in prepared["declaredOutputs"]:
        if sha256(Path(item["path"])) != item["sha256"]:
            raise ValueError("Answer deliverable changed after preparation")
    task_config = json.loads(task_config_path.read_text())
    os.environ["LAB_ROOT"] = str(lab_root)
    args = {"run_id": "judge-run", "task": task, "parallel": parallel_override or profile["parallel"]}
    factory = run_eval.Judge
    recorders = []
    def factory_with_recording(model):
        overrides = {"reasoning": {"effort": "medium"}} if framework == "vals-v1.1" and model == "gpt-5.5" else {}
        rec = RecordingJudge(factory(model=model), Path(prepared["labRoot"]) / "traces" / model, task_config, profile if framework == "aa-v1.0" else None, overrides)
        recorders.append(rec)
        return rec
    try:
        with patch.object(run_eval, "Judge", factory_with_recording):
            if framework == "aa-v1.0":
                with patch.object(scoring, "_match_deliverables", lambda original, actual, output_dir=None: dict(original)), patch.object(scoring, "_llm_match_deliverables", side_effect=RuntimeError("AA 1.0 forbids LLM deliverable matching")):
                    judge = factory_with_recording(profile["judgeModels"][0])
                    result = run_eval.evaluate_run(judge=judge, **args)
            elif resume_partial_dual and existing_scores:
                # Reuse completed, error-free per-judge scores_<model>.json and only run missing judge(s).
                judge_models = tuple(profile["judgeModels"])
                per_judge = {}
                for jm in judge_models:
                    pj_path = run_dir / f"scores_{jm}.json"
                    if pj_path.is_file():
                        saved = json.loads(pj_path.read_text(encoding="utf-8"))
                        if saved.get("n_grading_errors", 0) == 0 and saved.get("n_criteria", 0) == len(task_config["criteria"]):
                            per_judge[jm] = saved
                            continue
                        pj_path.unlink()
                    judge = factory_with_recording(jm)
                    scores = run_eval.evaluate_run(judge=judge, **args)
                    per_judge[jm] = scores
                    sp = run_dir / "scores.json"
                    if sp.exists():
                        sp.rename(pj_path)
                ungraded = {m: s["n_grading_errors"] for m, s in per_judge.items() if s.get("n_grading_errors")}
                if ungraded:
                    detail = ", ".join(f"{m}: {c}" for m, c in ungraded.items())
                    raise RuntimeError(f"Criteria could not be graded ({detail}); scores_dual.json was not written.")
                def crit_frac(s):
                    return s["n_passed"] / s["n_criteria"] if s.get("n_criteria") else 0.0
                dual_crit = sum(crit_frac(s) for s in per_judge.values()) / len(per_judge)
                dual_ap = sum(1.0 if s.get("all_pass") else 0.0 for s in per_judge.values()) / len(per_judge)
                result = {
                    "run_id": "judge-run",
                    "task": task,
                    "scored_at": datetime.now(timezone.utc).isoformat(),
                    "judges": list(judge_models),
                    "judge_profile": (
                        run_eval.STANDARD_DUAL_JUDGE_PROFILE
                        if set(judge_models) == set(run_eval.JUDGE_MODELS)
                        else run_eval.CUSTOM_DUAL_JUDGE_PROFILE
                    ),
                    "per_judge": per_judge,
                    "dual_criterion_pass": dual_crit,
                    "dual_all_pass_rate": dual_ap,
                    "all_pass": dual_ap == 1.0,
                }
                (run_dir / "scores_dual.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
            else:
                result = run_eval.evaluate_run_dual(judge_models=tuple(profile["judgeModels"]), **args)
    finally:
        for rec in recorders:
            rec.flush()
    for item in prepared["declaredOutputs"]:
        if sha256(Path(item["path"])) != item["sha256"]:
            raise ValueError("Answer deliverable mutated during evaluation")
    if framework == "aa-v1.0":
        n_errors = result.get("n_grading_errors", 0)
    else:
        n_errors = sum(j.get("n_grading_errors", 0) for j in result.get("per_judge", {}).values())
    status = "incomplete_grading_errors" if n_errors else "complete"
    receipt = {
        "schema": "judge-execution-v1",
        "identity": prepared["identity"],
        "framework": framework,
        "judges": profile["judgeModels"],
        "scoreStatus": status,
        "nGradingErrors": n_errors,
        "postEvalDeliverableShaVerified": True,
        "aggregation": result,
    }
    write_json(Path(prepared["labRoot"]) / "evaluation-receipt.json", receipt)
    return receipt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--framework", choices=["aa-v1.0", "vals-v1.1", "all"], default="all")
    parser.add_argument("--only", action="append")
    parser.add_argument("--inventory", default="audit/g4-artifact-inventory-v1.json")
    parser.add_argument("--task-root", default="datasets/harvey-initial-813305193c0c/tasks")
    parser.add_argument("--output-root", default="results/judge-v1")
    parser.add_argument("--allowed-source-root", action="append", required=True)
    parser.add_argument("--profiles", default="configs/judge-profiles-v1.json")
    parser.add_argument("--parallel", type=int, default=None)
    parser.add_argument("--resume-partial-dual", action="store_true")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--confirm-live", action="store_true")
    args = parser.parse_args()
    root = ROOT.resolve()
    profiles = json.loads((root / args.profiles).read_text())
    inventory_path = (root / args.inventory).resolve()
    inventory_sha = sha256(inventory_path)
    inventory = json.loads(inventory_path.read_text())
    output_root = (root / args.output_root).resolve()
    source_roots = [str((root / p).resolve()) for p in args.allowed_source_root]
    prepared = []
    for unit in inventory["units"]:
        identity = "|".join(unit["unitIdentity"])
        if args.framework != "all" and unit["unitIdentity"][0] != args.framework:
            continue
        if args.only and identity not in args.only:
            continue
        if not (unit["passed"] and all(unit["checks"].values())):
            raise ValueError(f"Unverified source unit: {identity}")
        prepared.append(prepare({**unit, "sourceInventorySha256": inventory_sha}, source_roots, output_root, (root / args.task_root).resolve(), profiles[unit["unitIdentity"][0]]))
    if not prepared:
        raise ValueError("Empty evaluation selection")
    if args.execute:
        if len(prepared) != 1:
            raise ValueError("Live pilot must select exactly one prepared unit")
        results = [evaluate(prepared[0], prepared[0]["identity"][0], profiles, args.confirm_live, parallel_override=args.parallel, resume_partial_dual=args.resume_partial_dual)]
    else:
        results = []
    manifest = {"schema": "judge-selection-v1", "preparedUnits": len(prepared), "modelCalls": 0, "evaluations": results, "units": prepared}
    if not args.only:
        write_json(output_root / (args.framework + "-selection.json"), manifest)
    print(json.dumps({key: value for key, value in manifest.items() if key != "units"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
