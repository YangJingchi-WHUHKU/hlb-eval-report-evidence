import json
import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

import judge_lab_outputs as jlo


class Payload:
    def model_dump(self, mode):
        return {"id": "fixture-response", "content": "not-a-provider-claims"}


class FakeDelegate:
    PROMPTS_DIR = jlo.ROOT / "vendor/harvey-labs-v1.4.0/lab_core/evaluation/prompts"

    def __init__(self, model):
        self.model = model
        self.provider = "google" if model.startswith("gemini") else "openai" if model.startswith("gpt") else "anthropic"
        self.prompts = []
        self.kwargs = []
        models = SimpleNamespace(generate_content=self.google)
        self.client = SimpleNamespace(models=models, responses=SimpleNamespace(create=self.openai), messages=SimpleNamespace(stream=self.anthropic))

    def evaluate(self, template, variables):
        rendered = template.format(**variables)
        self.prompts.append(rendered)
        if self.provider == "google":
            self.client.models.generate_content(model=self.model, contents=rendered, config={"temperature": 1.0})
        elif self.provider == "openai":
            self.client.responses.create(model=self.model, input=rendered, max_output_tokens=64000)
        else:
            with self.client.messages.stream(model=self.model, messages=[{"role": "user", "content": rendered}]) as stream:
                stream.get_final_message()
        return {"verdict": "pass", "reasoning": "fixture-only; not legal assessment"}

    def google(self, **kwargs):
        self.kwargs.append(kwargs)
        return Payload()

    def openai(self, **kwargs):
        self.kwargs.append(kwargs)
        return Payload()

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get_final_message(self):
            return Payload()

    def anthropic(self, **kwargs):
        self.kwargs.append(kwargs)
        return self.Stream()


class JudgeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.base = jlo.ROOT / "runtime/judge-tests" / f"{time.time_ns()}-{os.getpid()}"
        self.tasks = self.base / "tasks"
        self.source = self.base / "raw/unit"
        self.output = self.base / "evaluations"
        self.task = "antitrust-competition/analyze-antitrust-hsr-strategy"
        self.task_dir = self.tasks / self.task
        self.task_dir.mkdir(parents=True)
        (self.source / "output").mkdir(parents=True)
        self.task_config = {
            "title": "Fixture legal task",
            "instructions": "Follow this exact instruction",
            "criteria": [{"id": "C1", "title": "Test criterion", "match_criteria": "Evidence required", "deliverables": ["memo.docx"]}],
        }
        (self.task_dir / "task.json").write_text(json.dumps(self.task_config))
        self.profiles = json.loads((jlo.ROOT / "configs/judge-profiles-v1.json").read_text())
        self.inventory_sha = "0" * 64
        self.environment = dict(os.environ)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.environment)

    def docx(self, name="memo.docx"):
        path = self.source / "output" / name
        with ZipFile(path, "w") as package:
            package.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
            package.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
            package.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Fixture text</w:t></w:r></w:p></w:body></w:document>')
        return path

    def prepared(self, output_name="memo.docx"):
        path = self.docx(output_name)
        unit = {
            "unitIdentity": ["aa-v1.0", "kimi-k3-1", self.task],
            "category": "A",
            "details": {"recovery": str(self.source), "requiredDelivery": {"files": [{"path": str(path)}]}},
            "sourceInventorySha256": self.inventory_sha,
        }
        return jlo.prepare(unit, [str(self.source)], self.output, self.tasks, self.profiles["aa-v1.0"])

    def test_aa_real_preparation_and_prompt_with_exact_filename(self):
        record = self.prepared()
        delegates = []
        def factory(**kwargs):
            delegate = FakeDelegate(kwargs["model"])
            delegates.append(delegate)
            return delegate
        with patch("lab_core.evaluation.run_eval.Judge", side_effect=factory):
            result = jlo.evaluate(record, "aa-v1.0", self.profiles, approve_live=True)
        self.assertEqual(result["aggregation"]["score"], 1.0)
        self.assertEqual(result["judges"], ["gemini-3.1-pro-preview"])
        self.assertIn("Follow this exact instruction", delegates[0].prompts[0])
        self.assertIn("Test criterion", delegates[0].prompts[0])
        self.assertTrue((self.source / "output" / "memo.docx").is_file())
        observation = json.loads((Path(record["labRoot"]) / "traces/gemini-3.1-pro-preview/observations.json").read_text())
        self.assertEqual(observation[0]["response"], Payload().model_dump("json"))
        self.assertFalse(observation[0]["requestCapture"].startswith("transport-wire"))

    def test_aa_bad_filename_is_not_fuzzy_matched_or_sent_to_llm_matcher(self):
        record = self.prepared("alternative-file.docx")
        delegate = FakeDelegate("gemini-3.1-pro-preview")
        with patch("lab_core.evaluation.run_eval.Judge", return_value=delegate):
            result = jlo.evaluate(record, "aa-v1.0", self.profiles, approve_live=True)
        self.assertEqual(delegate.prompts, [])
        self.assertEqual(result["aggregation"]["score"], 0.0)
        self.assertEqual(result["aggregation"]["n_grading_errors"], 0)
        self.assertIn("deliverable not found", result["aggregation"]["criteria_results"][0]["reasoning"])

    def test_vals_native_dual_aggregation_and_medium(self):
        record = self.prepared()
        delegates = []
        def factory(**kwargs):
            delegate = FakeDelegate(kwargs["model"])
            delegates.append(delegate)
            return delegate
        with patch("lab_core.evaluation.run_eval.Judge", side_effect=factory):
            result = jlo.evaluate(record, "vals-v1.1", self.profiles, approve_live=True)
        self.assertEqual(result["aggregation"]["judge_profile"], "lab-standard-dual-v1")
        self.assertEqual(result["aggregation"]["dual_all_pass_rate"], 1.0)
        gpt = next(d for d in delegates if d.model == "gpt-5.5")
        self.assertEqual(gpt.kwargs[0]["reasoning"], {"effort": "medium"})
        self.assertTrue(gpt.kwargs[0].get("prompt_cache_key", "").startswith("hlab-"))

    def test_openai_prefix_slot_serializes_same_prefix_but_allows_distinct_prefixes(self):
        active_by_prefix = {"p1": 0, "p2": 0}
        max_by_prefix = {"p1": 0, "p2": 0}
        both_concurrent = False
        guard = jlo.threading.Lock()

        class SlowOpenAIDelegate(FakeDelegate):
            def openai(self, **kwargs):
                tag = "p1" if "PREFIX_ONE" in kwargs["input"] else "p2"
                with guard:
                    active_by_prefix[tag] += 1
                    max_by_prefix[tag] = max(max_by_prefix[tag], active_by_prefix[tag])
                    nonlocal both_concurrent
                    if active_by_prefix["p1"] >= 1 and active_by_prefix["p2"] >= 1:
                        both_concurrent = True
                time.sleep(0.05)
                with guard:
                    active_by_prefix[tag] -= 1
                return super().openai(**kwargs)

        delegate = SlowOpenAIDelegate("gpt-5.5")
        jlo.RecordingJudge(delegate, self.base / "trace-slot", request_overrides={"reasoning": {"effort": "medium"}})
        prompts = [
            f"PREFIX_ONE\n\n## Criterion\nC{i}" for i in range(4)
        ] + [
            f"PREFIX_TWO\n\n## Criterion\nC{i}" for i in range(4)
        ]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda p: delegate.evaluate(p, {}), prompts))
        self.assertEqual(max_by_prefix["p1"], 1)
        self.assertEqual(max_by_prefix["p2"], 1)
        self.assertTrue(both_concurrent)

    def test_trace_sequence_is_threadsafe(self):
        delegate = FakeDelegate("gemini-3.1-pro-preview")
        recorder = jlo.RecordingJudge(delegate, self.base / "trace")
        self.assertIsNotNone(recorder)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: delegate.evaluate("Grade this", {}), range(24)))
        events = json.loads((self.base / "trace/observations.json").read_text())
        self.assertEqual([event["sequence"] for event in events], list(range(1, 25)))
        self.assertTrue(all(event["ok"] for event in events))

    def test_no_new_grading_after_scores_exist(self):
        record = self.prepared()
        with patch("lab_core.evaluation.run_eval.Judge", side_effect=lambda **kwargs: FakeDelegate(kwargs["model"])):
            jlo.evaluate(record, "aa-v1.0", self.profiles, approve_live=True)
        with self.assertRaises(FileExistsError):
            jlo.evaluate(record, "aa-v1.0", self.profiles, approve_live=True)

    def test_two_independent_units_have_verified_input_and_live_gate(self):
        units = json.loads((jlo.ROOT / "audit/g4-artifact-inventory-v1.json").read_text())["units"]
        identities = [unit["unitIdentity"] for unit in units]
        self.assertEqual(len(identities), len({tuple(identity) for identity in identities}))
        self.assertEqual([sum(identity[0] == framework for identity in identities) for framework in ("aa-v1.0", "vals-v1.1")], [36, 36])
        record = self.prepared()
        record["labRoot"] = str(self.base / "unapproved-eval-root")
        with self.assertRaisesRegex(ValueError, "approved evaluation root"):
            jlo.evaluate(record, "aa-v1.0", self.profiles, approve_live=True)

    def test_native_failure_with_no_delivery_gets_fail_without_judge_call(self):
        unit = {
            "unitIdentity": ["aa-v1.0", "deepseek-v41-flash-1017", self.task],
            "category": "B",
            "details": {"recovery": None, "requiredDelivery": {"policy": "B_failed_terminal_outputs_not_required; no OOXML requirement", "presentCount": 0, "requiredCount": 1}},
            "sourceInventorySha256": self.inventory_sha,
        }
        record = jlo.prepare(unit, [str(self.source)], self.output, self.tasks, self.profiles["aa-v1.0"])
        delegate = FakeDelegate("gemini-3.1-pro-preview")
        with patch("lab_core.evaluation.run_eval.Judge", return_value=delegate):
            result = jlo.evaluate(record, "aa-v1.0", self.profiles, approve_live=True)
        self.assertEqual(result["aggregation"]["score"], 0.0)
        self.assertEqual(result["aggregation"]["n_grading_errors"], 0)
        self.assertEqual(result["aggregation"]["n_passed"], 0)
        self.assertEqual(delegate.prompts, [])

    def test_live_gate_and_unapproved_root_fail_closed(self):
        record = self.prepared()
        with self.assertRaisesRegex(ValueError, "without explicit pilot approval"):
            jlo.evaluate(record, "aa-v1.0", self.profiles)
        bad = {"unitIdentity": ["aa-v1.0", "kimi-k3-1", self.task], "category": "A", "details": {"recovery": str(self.source), "requiredDelivery": {"files": []}}, "sourceInventorySha256": self.inventory_sha}
        with self.assertRaisesRegex(ValueError, "Unapproved source root"):
            jlo.prepare(bad, [str(self.base / "elsewhere")], self.output, self.tasks, self.profiles["aa-v1.0"])

    def test_aa_preserves_literal_braces_in_instructions_and_output(self):
        self.task_config["instructions"] = "Draft {PartyA} indemnity with JSON {\"key\": 1} and {unmatched"
        self.task_config["criteria"][0]["match_criteria"] = "Check {clause_id} is present"
        (self.task_dir / "task.json").write_text(json.dumps(self.task_config))
        path = self.source / "output" / "memo.docx"
        with ZipFile(path, "w") as package:
            package.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
            package.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
            package.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Body with {PartyA} and {raw_brace</w:t></w:r></w:p></w:body></w:document>')
        unit = {
            "unitIdentity": ["aa-v1.0", "kimi-k3-1", self.task],
            "category": "A",
            "details": {"recovery": str(self.source), "requiredDelivery": {"files": [{"path": str(path)}]}},
            "sourceInventorySha256": self.inventory_sha,
        }
        record = jlo.prepare(unit, [str(self.source)], self.output, self.tasks, self.profiles["aa-v1.0"])
        delegates = []
        def factory(**kwargs):
            delegate = FakeDelegate(kwargs["model"])
            delegates.append(delegate)
            return delegate
        with patch("lab_core.evaluation.run_eval.Judge", side_effect=factory):
            result = jlo.evaluate(record, "aa-v1.0", self.profiles, approve_live=True)
        self.assertEqual(result["aggregation"]["n_grading_errors"], 0)
        self.assertEqual(result["aggregation"]["score"], 1.0)
        self.assertIn("Draft {PartyA} indemnity", delegates[0].prompts[0])
        self.assertIn("Body with {PartyA} and {raw_brace", delegates[0].prompts[0])
        self.assertIn("Check {clause_id} is present", delegates[0].prompts[0])

    def test_vals_keeps_native_deliverable_matching(self):
        record = self.prepared("alternative-file.docx")
        delegates = []
        def factory(**kwargs):
            delegate = FakeDelegate(kwargs["model"])
            delegates.append(delegate)
            return delegate
        with patch("lab_core.evaluation.run_eval.Judge", side_effect=factory):
            result = jlo.evaluate(record, "vals-v1.1", self.profiles, approve_live=True)
        self.assertEqual(result["aggregation"]["dual_all_pass_rate"], 1.0)
        self.assertEqual(len(delegates), 2)
        self.assertTrue(all(len(d.prompts) == 1 for d in delegates))
        self.assertIn("Fixture text", delegates[0].prompts[0])
        # Verify Anthropic prompt cache control splits prefix cleanly without mutating text
        claude = next(d for d in delegates if d.model == "claude-sonnet-4-6")
        sys_blocks = claude.kwargs[0]["system"]
        user_text = claude.kwargs[0]["messages"][0]["content"]
        self.assertEqual(sys_blocks[0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(sys_blocks[0]["text"] + "\n\n" + user_text, claude.prompts[0])

    def test_aa_grading_error_sets_incomplete_status_and_blocks_regrade_on_per_judge_scores(self):
        record = self.prepared()
        class FailingDelegate(FakeDelegate):
            def evaluate(self, template, variables):
                raise RuntimeError("synthetic provider timeout")
        with patch("lab_core.evaluation.run_eval.Judge", side_effect=lambda **kwargs: FailingDelegate(kwargs["model"])):
            result = jlo.evaluate(record, "aa-v1.0", self.profiles, approve_live=True)
        self.assertEqual(result["scoreStatus"], "incomplete_grading_errors")
        self.assertEqual(result["nGradingErrors"], 1)
        self.assertTrue(result["postEvalDeliverableShaVerified"])
        # Simulate partial dual judge file scores_<model>.json blocking silent overwrite
        run_dir = Path(record["labRoot"]) / "results/judge-run"
        (run_dir / "scores.json").unlink()
        (run_dir / "scores_claude-sonnet-4-6.json").write_text("{}")
        with self.assertRaises(FileExistsError):
            jlo.evaluate(record, "vals-v1.1", self.profiles, approve_live=True)

    def test_vals_dual_grading_error_raises_and_preserves_per_judge_files(self):
        record = self.prepared()
        class HalfFailingDelegate(FakeDelegate):
            def evaluate(self, template, variables):
                if self.model == "gpt-5.5":
                    raise RuntimeError("synthetic gpt timeout")
                return super().evaluate(template, variables)
        with patch("lab_core.evaluation.run_eval.Judge", side_effect=lambda **kwargs: HalfFailingDelegate(kwargs["model"])), self.assertRaisesRegex(RuntimeError, "gpt-5.5: 1"):
            jlo.evaluate(record, "vals-v1.1", self.profiles, approve_live=True)
        run_dir = Path(record["labRoot"]) / "results/judge-run"
        self.assertTrue((run_dir / "scores_claude-sonnet-4-6.json").is_file())
        self.assertTrue((run_dir / "scores_gpt-5.5.json").is_file())
        self.assertFalse((run_dir / "scores_dual.json").exists())
        # Subsequent evaluate() refuses to overwrite partial dual files
        with self.assertRaises(FileExistsError):
            jlo.evaluate(record, "vals-v1.1", self.profiles, approve_live=True)


if __name__ == "__main__":
    unittest.main()
