import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import traceback
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCAL_SCRIPTS = ROOT / "scripts"
LEGACY_SCRIPTS = ROOT.parent / "harvey-lab-public-evaluation" / "scripts"
# Our own scripts come first. These modules were originally borrowed from the sibling
# project because this tree did not carry them; they are now vendored here, and some
# (harness_checkpoint) resolve their project root from __file__, so the sibling copy
# would reject paths under this tree. Keep the sibling as a fallback only for modules
# this tree still lacks.
# Our own scripts must win even when the caller already put this directory on
# PYTHONPATH under the sibling project's name: several modules (harness_checkpoint)
# resolve their project root from __file__, so the sibling copy rejects paths that
# live under this tree. Remove any existing entry first, then re-insert at the front.
for _candidate in (LEGACY_SCRIPTS, LOCAL_SCRIPTS):
    _as_text = str(_candidate)
    if not _candidate.is_dir():
        continue
    while _as_text in sys.path:
        sys.path.remove(_as_text)
    sys.path.insert(0, _as_text)

from pydantic import SecretStr

from docker_podman_compat import enable_docker_podman_backend
from hlab_execution import AttemptObservation, file_inventory, make_first_request_guard, prepare_recovery, restore_checkpoint_files
from hlab_model_library import ModelLibraryAdapter
from hlab_observation import ObservedToolExecutor
from hlab_tools import ValsToolExecutor
from evidence_contract import first_http_attempt, transport_complete
from lab_core import paths
from lab_core.harness.agent_loop import run_agent
from lab_core.harness.run import DEFAULT_SKILLS, build_system_preamble, load_skills, load_task, setup_skill_scripts
from lab_core.harness.tools import get_all_tool_definitions
from lab_core.sandbox.sandbox import Sandbox
from model_library.agent.config import HistoryCompaction
from model_library.base import LLMConfig
from model_library.custom_register_models import load_custom_model_configs
from model_library.logging import set_logging
from model_library.providers.openai.openai import OpenAIConfig



def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def atomic_record(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".pending")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    os.replace(temporary, path)


def main(args):
    work_root = args.execution_root.resolve()
    profile_path = (work_root / "configs" / args.profile).resolve()
    expected_sha = os.environ.get("HLAB_EXPECTED_PROFILE_SHA256")
    if expected_sha and sha(profile_path) != expected_sha:
        raise ValueError("Execution profile differs from the approved manifest")
    profile = json.loads(profile_path.read_text())
    deployment_endpoint = os.environ.get("HLAB_OPENAI_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or profile["endpoint"]
    if profile["profileId"] not in {"vals-1.4-public-v1", "vals-aligned-v2"} or profile["judgeEnabled"]:
        raise ValueError("Wrong execution profile or judge unexpectedly enabled")
    matrix_path = (work_root / "configs" / args.matrix).resolve()
    allowed_tasks = set(json.loads(matrix_path.read_text())["tasks"])
    os.environ["HLAB_CHECKPOINT_ROOT"] = str(work_root)
    if args.resume_parent and args.kill_after_first_checkpoint:
        raise ValueError("Recovery is itself a separate continuation, not another kill test")
    if args.model not in profile["modelIds"] or args.task not in allowed_tasks:
        raise ValueError("Unknown execution cell")
    import re
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", args.run_id):
        raise ValueError("Unsafe run identifier")
    namespace = args.results_namespace.strip("/")
    if ".." in Path(namespace).parts:
        raise ValueError("Unsafe results namespace")
    run_dir = work_root / namespace / ("vals-v1.1" if not args.resume_parent else "vals-recovery-v1.1") / args.model / args.task / args.run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    workspace, output = run_dir / "workspace", run_dir / "output"
    workspace.mkdir()
    output.mkdir()
    receipt = {
        "kind": "vals-recovery" if args.resume_parent else "vals-primary",
        "status": "starting", "pid": os.getpid(), "task": args.task, "model": args.model,
        "profile": profile, "profileSha256": sha(profile_path),
        "runners": {name: sha(ROOT / "scripts" / f"{name}.py") for name in ("run_vals_smoke", "hlab_model_library", "hlab_tools", "hlab_compaction", "hlab_observation", "hlab_execution")},
        "judgeRequestsSent": 0, "nativeOutputUsedForJudge": False,
        "deploymentEndpoint": deployment_endpoint,
        "deploymentEndpointSource": "HLAB_OPENAI_BASE_URL" if os.environ.get("HLAB_OPENAI_BASE_URL") else "OPENAI_BASE_URL" if os.environ.get("OPENAI_BASE_URL") else "configs/vals-1.4-public-v1.json:endpoint",
        "startedAt": time.time(), "executionRoot": str(work_root),
    }
    atomic_record(run_dir / "receipt.json", receipt)
    sandbox = adapter = observation = connection = None
    recovery = None
    try:
        if profile.get("sandboxImplementation") != "controlled-harbor-docker-v1":
            raise ValueError("Only the explicitly accepted compatible backend is authorized")
        os.environ["LAB_SANDBOX_ENGINE"] = "docker"
        restore_backend, docker_commands = enable_docker_podman_backend()
        if args.resume_parent:
            recovery = prepare_recovery(work_root, profile, args)
            if args.checkpoint_seq is None:
                raise ValueError("A recovery must name the exact after-tool-pair event sequence")
            if args.checkpoint_seq != recovery["selection"].get("seq"):
                raise ValueError("Checkpoint sequence binding differs from the selected safe boundary")
            receipt["resume"] = {"parentRun": args.resume_parent, "checkpoint": recovery["selection"]}
        os.environ["LAB_ROOT"] = str(work_root / "datasets/harvey-initial-813305193c0c")
        paths.load_env()
        task = load_task(args.task)
        sandbox = Sandbox(
            documents_dir=Path(task["docs_dir"]), output_dir=output, workspace_dir=workspace,
            image=profile["sandboxImage"], network="none", default_timeout=profile["shellTimeoutSeconds"], extra_env={},
        )
        sandbox.start()
        receipt["dockerCommands"] = docker_commands
        receipt["sandboxReady"] = True
        receipt["containerName"] = sandbox.container_name
        receipt["inputDocuments"] = file_inventory(Path(task["docs_dir"]))
        if recovery:
            restore_checkpoint_files(recovery["parent"], recovery["selection"], workspace, output)
        inspection = json.loads(subprocess.check_output(["docker", "inspect", sandbox.container_name], text=True))[0]
        receipt["sandboxConfiguration"] = inspection["HostConfig"]
        receipt["imageDigests"] = json.loads(subprocess.check_output(["docker", "image", "inspect", profile["sandboxImage"], "--format={{json .RepoDigests}}"], text=True))
        required_digest = profile["sandboxImageDigest"]
        if not any(item.endswith("@" + required_digest) for item in receipt["imageDigests"]):
            raise RuntimeError("Sandbox image is not the frozen digest")
        forbidden_names = {"OPENAI_API_KEY", "INFERHUB_API_KEY", "KIMIXYZ_API_KEY"}
        container_environment = {item.split("=", 1)[0] for item in inspection["Config"].get("Env", [])}
        receipt["forbiddenEnvironmentNamesPresent"] = sorted(forbidden_names.intersection(container_environment))
        receipt["networkDisconnectedVerified"] = sandbox.exec("python -c \"import socket; socket.create_connection(('1.1.1.1',80), timeout=1)\"", timeout=5).returncode != 0
        receipt["documentsReadOnlyVerified"] = sandbox.exec("printf denied > /workspace/documents/.hlab-write-probe", timeout=5).returncode != 0
        ownership_probe = sandbox.exec("printf probe > /workspace/output/.g2-write-probe && stat -c %u /workspace/output/.g2-write-probe && rm /workspace/output/.g2-write-probe", timeout=5)
        receipt["outputWritableVerified"] = ownership_probe.returncode == 0 and ownership_probe.stdout.strip().isdigit() and int(ownership_probe.stdout.strip()) == os.getuid()
        receipt["outputFileOwnerUid"] = os.getuid() if receipt["outputWritableVerified"] else None
        receipt["timeoutBehaviorVerified"] = sandbox.exec("sleep 3", timeout=1).timed_out
        receipt["nativeUidAccount"] = os.getuid()
        if not all((receipt["networkDisconnectedVerified"], receipt["documentsReadOnlyVerified"], receipt["outputWritableVerified"], receipt["timeoutBehaviorVerified"])) or receipt["forbiddenEnvironmentNamesPresent"]:
            raise RuntimeError("Sandbox security gate failed")
        atomic_record(run_dir / "receipt.json", receipt)
        effective_cap = profile["resultCharacterCap"]
        cap_override = None
        if args.result_cap is not None:
            cap_override = None if args.result_cap.lower() == "none" else int(args.result_cap)
            if cap_override is not None and cap_override < 1:
                raise ValueError("--result-cap must be a positive integer or 'none'")
            effective_cap = cap_override
            receipt["resultCapOverride"] = {
                "profileValue": profile["resultCharacterCap"],
                "effectiveValue": cap_override,
                "source": "cli --result-cap (controlled comparison, not the profile)",
            }
        executor = ObservedToolExecutor(ValsToolExecutor(
            sandbox=sandbox, shell_timeout=profile["shellTimeoutSeconds"], enable_finish=True,
            max_result_chars=effective_cap, image_support=True,
        ))
        skills = [name for name in DEFAULT_SKILLS if name in {"docx", "pptx", "xlsx"}]
        system_prompt = build_system_preamble(True) + load_skills(skills)
        setup_skill_scripts(skills, workspace)
        secret = recovery["historySecret"] if recovery else os.urandom(32)
        load_custom_model_configs(work_root / "configs/inferhub-registry-v1.yaml")
        api_key = os.environ.get("INFERHUB_API_KEY") or os.environ.get("KIMIXYZ_API_KEY") or os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("An explicit inferhub identity is required")
        config = LLMConfig(
            custom_endpoint=deployment_endpoint,
            custom_api_key=SecretStr(api_key),
            registry_key=f"openai/{args.model}", max_tokens=profile["sampling"]["maxTokens"],
            temperature=profile["sampling"]["temperature"], top_p=profile["sampling"]["topP"].get(args.model),
            reasoning=True, reasoning_effort=profile["sampling"]["reasoningEffort"],
            supports_tools=True, native=True,
            provider_config=OpenAIConfig(
                use_completions=True,
                # Non-streaming was hardcoded here, which hid all progress during a turn:
                # a long generation looks identical to a hung one. The profile now decides.
                # Default stays False so historical runs and their receipts stay reproducible.
                stream_completions=bool(profile.get("streamCompletions", False)),
            ),
        )
        set_logging(enable=False)
        receipt["streamCompletions"] = bool(profile.get("streamCompletions", False))
        adapter = ModelLibraryAdapter(
            args.model, config, reasoning_effort=profile["sampling"]["reasoningEffort"],
            compaction=HistoryCompaction(**profile["compaction"]), compaction_directory=run_dir / "compaction",
            finish_nudge=profile["finishNudge"], history_secret_path=None if recovery else run_dir / "private/history.key",
            history_secret=secret if recovery else None,
            observer=lambda kind, payload: observation(kind, payload) if observation else None,
        )
        observation = AttemptObservation(adapter, executor, run_dir, workspace, output, {
            "task": args.task, "model": args.model, "framework": "vals-v1.1",
            "runId": args.run_id, "executionRoot": str(work_root), "lineageKind": receipt["kind"],
        }, kill_after_first_checkpoint=args.kill_after_first_checkpoint, keep_last_checkpoints=args.keep_last_checkpoints)
        adapter.bind_tool_executor(executor)
        if recovery:
            adapter.restore_checkpoint(recovery["parent"] / recovery["selection"]["directory"], executor, compaction_directory=run_dir / "compaction")
            expected = recovery["expectedSha256"]
            observation.recorder.requestGuard = make_first_request_guard(observation.recorder, receipt, expected)
        connection = adapter.attach_client(observation.recorder)
        tools = get_all_tool_definitions(enable_finish=True)
        result = run_agent(
            adapter=adapter, system_prompt=system_prompt, user_prompt=task["instructions"],
            tool_executor=executor, tools=tools, max_turns=profile["maxTurns"],
            transcript_path=str(run_dir / "transcript.jsonl"),
        )
        required = []
        for name in task["config"]["deliverables"]:
            target = (output / name).resolve()
            if not target.is_relative_to(output.resolve()) or not target.is_file():
                required.append({"path": name, "present": False, "ooxmlReadable": None})
                continue
            readable = None
            if target.suffix in {".docx", ".xlsx", ".pptx"}:
                try:
                    with zipfile.ZipFile(target) as archive:
                        readable = archive.testzip() is None
                except (OSError, zipfile.BadZipFile):
                    readable = False
            required.append({"path": name, "present": True, "ooxmlReadable": readable, "bytes": target.stat().st_size, "sha256": sha(target)})
        rows = [json.loads(line) for line in (observation.recorder.path).read_text().splitlines() if line]
        receipt.update({
            "nativeResult": result,
            "requiredOutputs": required,
            "outputFiles": file_inventory(output),
            "completeTransportObserved": transport_complete(rows),
            "checkpoints": observation.checkpoints,
            "status": "returned" if result["finish_reason"] == "finish_tool" and all(item["present"] and item["ooxmlReadable"] is not False for item in required) else "failed",
        })
        if recovery:
            # `first_http_attempt` already filters on kind == "http_attempt", so `first`
            # is a transport event rather than a model message. Read requestBody with
            # `.get` anyway: a row emitted before the body was written would otherwise
            # raise KeyError here and be recorded as a model failure.
            first = first_http_attempt(rows)
            first_body = (first or {}).get("requestBody") or {}
            receipt["resume"]["firstRequestVerified"] = (
                first_body.get("sha256") is not None
                and first_body.get("sha256") == recovery["expectedSha256"]
            )
            if not receipt["resume"]["firstRequestVerified"]:
                raise RuntimeError(
                    "Wire continuation proof failed: first http_attempt "
                    f"{'missing' if first is None else 'has no requestBody sha256'}"
                )
        receipt["postDeliveryCheckpointEligible"] = not adapter._calls and adapter.last_query_result is None
        atomic_record(run_dir / "receipt.json", receipt)
    except BaseException as error:
        receipt["status"] = "failed"
        receipt["error"] = {"type": type(error).__name__, "message": str(error)[:16000], "traceback": traceback.format_exc()[:24000]}
    finally:
        if connection is not None:
            try:
                observation.recorder.restore(connection["root"], connection)
            except BaseException as error:
                receipt["observerCleanupError"] = str(error)[:4000]
                receipt["status"] = "failed"
        if adapter is not None:
            adapter.close()
        if sandbox is not None:
            name = sandbox.container_name
            receipt["containerName"] = name
            sandbox.stop()
            inspection = subprocess.run(["docker", "inspect", name], capture_output=True, text=True, timeout=60) if name else None
            receipt["containerCleanupVerified"] = inspection is not None and inspection.returncode != 0 and "no such" in inspection.stderr.lower()
            if not receipt["containerCleanupVerified"]:
                receipt["status"] = "failed"
        if 'restore_backend' in locals():
            restore_backend()
        receipt["completedAt"] = time.time()
        receipt["elapsedSeconds"] = receipt["completedAt"] - receipt["startedAt"]
        receipt["outputFiles"] = file_inventory(output)
        atomic_record(run_dir / "receipt.json", receipt)
    print(json.dumps({key: receipt.get(key) for key in ("kind", "task", "model", "runId", "status", "containerCleanupVerified", "outputFiles")}, ensure_ascii=False))
    return 0 if receipt["status"] == "returned" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--execution-root", required=True, type=Path)
    parser.add_argument("--task", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--resume-parent", default=None)
    parser.add_argument("--checkpoint-seq", type=int, default=None)
    parser.add_argument("--kill-after-first-checkpoint", action="store_true")
    parser.add_argument("--profile", default="vals-1.4-public-v1.json",
                        help="Profile file under configs/. Defaults to the historical v1 profile so "
                             "existing receipts and their bound SHA stay reproducible.")
    parser.add_argument("--matrix", default="rollout-matrix-v1.json",
                        help="Task allowlist matrix JSON under configs/. Defaults to rollout-matrix-v1.json.")
    parser.add_argument("--results-namespace", default="results/g4",
                        help="Relative results namespace under --execution-root. Defaults to results/g4.")
    parser.add_argument("--keep-last-checkpoints", type=int, default=None,
                        help="Rolling checkpoint retention: always keep checkpoint 0001 plus the latest N checkpoints. "
                             "Default None keeps all checkpoints (historical behavior).")
    parser.add_argument("--result-cap", default=None,
                        help="Override resultCharacterCap for a controlled comparison. Accepts an "
                             "integer, or 'none' to reproduce native Harvey v1.1.0 behavior (no cap). "
                             "Recorded in the receipt as an explicit deviation from the profile.")
    raise SystemExit(main(parser.parse_args()))
