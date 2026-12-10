import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from judge_lab_outputs import ROOT, RecordingJudge, sha256, write_json
from lab_core.evaluation import run_eval, scoring
from lab_core.evaluation.judge import PROMPTS_DIR as NATIVE_PROMPTS_DIR


class OfflineEncoder:
    PROMPTS_DIR = NATIVE_PROMPTS_DIR
    provider = "google"
    model = "gemini-3.1-pro-preview"

    def __init__(self):
        self.client = SimpleNamespace(models=SimpleNamespace(generate_content=None))

    recorder = None

    def evaluate(self, template, _variables):
        if self.recorder is None:
            raise RuntimeError("Unbound offline encoder")
        rendered = template.format(**_variables)
        with self.recorder._call({"model": self.model, "contents": rendered, "config": {"offlineAssemblyOnly": True}}) as event:
            event["response"] = {"offlineAssemblyOnly": True, "semanticJudgeCalls": 0}
        return {"verdict": "pass", "reasoning": "Offline conversion/assembly probe only. No legal judgment."}


def main():
    manifest_path = ROOT / "results/judge-v1/all-selection.json"
    documents = json.loads(manifest_path.read_text())
    if documents["preparedUnits"] != 72 or documents["modelCalls"] != 0:
        raise ValueError("Unexpected evaluation-plane selection")
    if len({tuple(unit["identity"]) for unit in documents["units"]}) != 72:
        raise ValueError("Duplicate evaluation identity")
    selected = []
    for unit in documents["units"]:
        lab_root = Path(unit["labRoot"]).resolve()
        if not lab_root.is_relative_to((ROOT / "results/judge-v1").resolve()):
            raise ValueError("Evaluation outside approved root")
        if json.loads((lab_root / "prepared.json").read_text()) != unit:
            raise ValueError("Evaluation identity or source binding changed")
        task = "/".join(unit["identity"][2:])
        task_path = (lab_root / "tasks" / task / "task.json").resolve()
        if sha256(task_path) != unit["taskJsonSha256"]:
            raise ValueError("Task input changed")
        task_config = json.loads(task_path.read_text())
        run_eval.validate_task_config(task_config, task_path)
        for item in unit["declaredOutputs"]:
            if sha256(Path(item["path"])) != item["sha256"]:
                raise ValueError("Frozen deliverable changed")
        if unit["identity"][1] == "kimi-k3-1" and task == "antitrust-competition/analyze-antitrust-hsr-strategy":
            selected.append((unit, task_config))
    if len(selected) != 2:
        raise ValueError("Expected exactly one AA and one VALS real conversion case")
    summaries = []
    for unit, task_config in selected:
        framework, model, task = unit["identity"]
        trace_dir = ROOT / "results/judge-v1/verification-v1" / framework / model / task
        encoder = OfflineEncoder()
        recorder = RecordingJudge(encoder, trace_dir / "sdk-events", task_config, unit["profile"] if framework == "aa-v1.0" else None)
        encoder.recorder = recorder
        if framework == "aa-v1.0":
            match_ctx = patch.object(scoring, "_match_deliverables", lambda original, actual, output_dir=None: dict(original))
        else:
            match_ctx = patch.object(scoring, "_llm_match_deliverables", side_effect=RuntimeError("Unexpected live filename matching during offline verification"))
        with match_ctx, patch.object(scoring, "_llm_match_deliverables", side_effect=RuntimeError("Unexpected live filename matching during offline verification")):
            result = scoring.score_rubric(
                criteria=task_config["criteria"],
                run_dir=Path(unit["labRoot"]) / "results/judge-run",
                judge=recorder,
                task_desc=task_config["title"],
                parallel=1,
            )
        if result.n_grading_errors:
            raise ValueError(f"Conversion error: {result.criteria_results}")
        prompts = []
        if len(recorder.events) != len(task_config["criteria"]):
            raise ValueError("Incomplete actual judge-input construction")
        for criterion, event in zip(task_config["criteria"], recorder.events):
            prompt = event["request"]["contents"]
            if task_config["title"] not in prompt or criterion["title"] not in prompt or criterion["match_criteria"] not in prompt:
                raise ValueError("Complete task or criterion not present in judge input")
            if framework == "aa-v1.0" and (task_config["instructions"] not in prompt or "<task_context_for_work_product>" not in prompt):
                raise ValueError("Missing AA prompt context or full instructions")
            if framework == "vals-v1.1" and "## Agent's Output" not in prompt:
                raise ValueError("Missing Harvey prompt context")
            prompt_path = trace_dir / "prompts" / f"{criterion['id']}.txt"
            prompt_path.parent.mkdir(parents=True, exist_ok=True)
            prompt_path.write_text(prompt, encoding="utf-8")
            prompts.append({"criterionId": criterion["id"], "path": str(prompt_path), "characters": len(prompt), "sha256": sha256(prompt_path)})
        summary = {
            "identity": unit["identity"],
            "semanticJudgeCalls": 0,
            "conversionAssemblyOnly": True,
            "scoreStatus": "not_semantically_scored",
            "pandocVersion": result.pandoc_version,
            "criteriaConverted": len(prompts),
            "prompts": prompts,
            "outputShaVerified": True,
        }
        write_json(trace_dir / "verification.json", summary)
        summaries.append(summary)
    report = {
        "schema": "real-judge-input-verification-v1",
        "preparedUnits": 72,
        "aaUnits": sum(unit["identity"][0] == "aa-v1.0" for unit in documents["units"]),
        "valsUnits": sum(unit["identity"][0] == "vals-v1.1" for unit in documents["units"]),
        "sourceInventorySha256": sha256(manifest_path),
        "cases": summaries,
        "semanticJudgeCalls": 0,
        "pass": True,
    }
    write_json(ROOT / "audit/judge-input-verification-v1.json", report)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
