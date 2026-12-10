import hashlib
import inspect
import json
from pathlib import Path



def sha_file(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def aa_parent_binding(root, parent_attempt, model, task_id, results_namespace="results/aa-v1.0", source_root=None):
    source_root = Path(source_root).resolve() if source_root is not None else Path(root).resolve()
    parent = parent_attempt if isinstance(parent_attempt, Path) else Path(parent_attempt)
    profile = json.loads((root / "configs/aa-v1.0.json").read_text())
    parent = (source_root / parent).resolve()
    primary_roots = [(source_root / "results/aa-v1.0").resolve(), (source_root / "results/g4/aa-v1.0").resolve()]
    if not any(parent.is_relative_to(directory) for directory in primary_roots):
        raise ValueError("AA resume parent is outside the protected primary result roots")
    receipt = json.loads((parent / "receipt.json").read_text())
    if receipt["task"] != task_id or receipt["model"] != model:
        raise ValueError("Parent task/model does not agree with selected resume entry")
    if source_root != Path(root).resolve() or receipt.get("profileSha256"):
        source_config_path = source_root / "configs/aa-v1.0.json"
        source_profile = json.loads(source_config_path.read_text())
        def differences(before, after, prefix=""):
            if isinstance(before, dict) and isinstance(after, dict):
                return [path for key in set(before) | set(after) for path in differences(before.get(key), after.get(key), prefix + "." + key if prefix else key)]
            return [] if before == after else [prefix]
        allowed = {"generation.authorizedEnvironmentFallbacks", "sessionIsolation.credentials"}
        changed = differences(source_profile, profile)
        if any(item not in allowed for item in changed):
            raise RuntimeError("AA parent profile has semantic execution drift: " + ",".join(changed))
        import hashlib
        if receipt.get("profileSha256") and receipt["profileSha256"] not in {hashlib.sha256(source_config_path.read_bytes()).hexdigest(), hashlib.sha256((root / "configs/aa-v1.0.json").read_bytes()).hexdigest()}:
            raise RuntimeError("AA receipt is not bound to either approved profile")
    events = [json.loads(line) for line in (parent / "trace/events.jsonl").read_text().splitlines()]
    return parent, profile, receipt, events


def select_aa_checkpoint(events, seq=None, allow_legacy_payload=False):
    candidates = []
    for event in events:
        if event.get("kind") != "aa_native_checkpoint":
            continue
        if event.get("origin", {}).get("source") != "observer-next-generation":
            continue
        if not any(message.get("role") == "tool" for message in event["state"]["msgs"]):
            continue
        source_kind = "legacy-checkpoint-event-payload" if "stateSnapshot" not in event else "persisted-native-state-snapshot"
        if seq is not None and event.get("seq") != seq:
            continue
        if source_kind.startswith("legacy") and not allow_legacy_payload:
            continue
        if type(event["origin"].get("nextGenerationIndex")) is not int:
            continue
        candidates.append(event)
    if not candidates:
        raise RuntimeError("No eligible real AA checkpoint for full continuation")
    durable = [event for event in candidates if "stateSnapshot" in event]
    selected = durable[-1] if durable else candidates[-1]
    if selected["origin"]["nextGenerationIndex"] < 2:
        raise RuntimeError("Selected checkpoint has no subsequent model generation")
    return selected


def read_transport_body(parent, event):
    blob = event["requestBody"]
    path = (parent / "trace" / blob["path"]).resolve()
    if not path.is_relative_to(parent) or not path.is_file():
        raise RuntimeError("Original request body is outside its parent attempt")
    raw = path.read_bytes()
    if blob.get("readable") is not True or len(raw) != blob["bytes"] or hashlib.sha256(raw).hexdigest() != blob["sha256"]:
        raise RuntimeError("Original request bytes do not match the recorded receipt")
    return raw, json.loads(raw)


def prepare_aa_state(root, parent, state_event, model, task, snapshot=None, source_root=None):
    from replay_aa_checkpoint import read_parent_snapshot, expected_next_request, load_native_state
    profile = json.loads((root / "configs/aa-v1.0.json").read_text())
    state = load_native_state(state_event, task["instructions"])
    events = [json.loads(line) for line in (parent / "trace/events.jsonl").read_text().splitlines()]
    expected_request, expected_body, expected_sha = expected_next_request(root, parent, events, state_event, profile, model)
    raw_state, source_kind = read_parent_snapshot(Path(source_root).resolve() if source_root is not None else root, parent, state_event)
    sequence = state_event["seq"]
    snapshot = snapshot or parent / "native-cache/workspace-snapshots" / f"{sequence:04d}"
    manifest = snapshot / "manifest.json"
    if not manifest.is_file():
        raise FileNotFoundError(f"AA workspace snapshot is missing: {manifest}")
    if json.loads(manifest.read_text()) != state_event["workspaceFiles"]:
        raise RuntimeError("Workspace manifest differs from checkpoint event")
    expected_files = {entry["path"]: entry["sha256"] for entry in state_event["workspaceFiles"]}
    return {
        "profile": profile,
        "state": state,
        "sourceKind": source_kind,
        "sourceStateSha256": hashlib.sha256(raw_state).hexdigest(),
        "expectedRequest": expected_request,
        "expectedBody": expected_body,
        "expectedRequestSha256": expected_sha,
        "snapshot": snapshot,
        "expectedFiles": expected_files,
        "checkpointEvent": state_event,
        "checkpointHash": sha_file(manifest),
    }


def prepare_vals_state(root, parent, model, seq=None):
    profile = json.loads((root / "configs/vals-v1.1.json").read_text())
    from harness_checkpoint import owned_path
    parent = owned_path(parent)
    if not parent.is_relative_to(root / "results/vals-v1.1"):
        raise ValueError("Vals resume parent is outside the protected result root")
    receipt = json.loads((parent / "receipt.json").read_text())
    if receipt["model"] != model:
        raise ValueError("Vals parent model differs from checkpoint selection")
    task = json.loads((root / profile["dataset"]["materializationRoot"] / "tasks" / receipt["task"] / "task.json").read_text())
    candidates = []
    for info in receipt["nativeObservation"]["checkpoints"]:
        if seq is not None and info["index"] != seq:
            continue
        checkpoint = Path(info["checkpoint"]).resolve()
        if not checkpoint.is_relative_to(parent):
            raise RuntimeError("Vals checkpoint is outside its parent attempt")
        if checkpoint.suffix != ".json" or not checkpoint.is_file():
            raise FileNotFoundError(checkpoint)
        state = json.loads(checkpoint.read_bytes())
        if state["toolState"].get("finished") is not False:
            continue
        candidates.append((info, checkpoint, state))
    if not candidates:
        raise RuntimeError("No unfinished native Vals checkpoint matches selection")
    events = [json.loads(line) for line in (parent / "trace/events.jsonl").read_text().splitlines()]
    http = [event for event in events if event.get("kind") == "http_attempt"]
    selected = None
    for candidate_info, candidate_checkpoint, candidate_state in reversed(candidates):
        candidate_control = [event for event in events if event.get("kind") == "checkpoint" and event.get("checkpointSha256") == candidate_info["checkpointSha256"]]
        if len(candidate_control) != 1:
            raise RuntimeError("Cannot bind the snapshot to one native checkpoint event")
        if any(event["seq"] > candidate_control[0]["seq"] for event in http):
            info, checkpoint, state, control = candidate_info, candidate_checkpoint, candidate_state, candidate_control
            selected = (info, checkpoint, state, control)
            break
    if selected is None:
        raise RuntimeError("No native Vals checkpoint has an after-tool boundary followed by a real model request")
    info, checkpoint, state = selected[:3]
    if state.get("schema") != "lab-native-harness-checkpoint/v1":
        raise RuntimeError("Unexpected Vals checkpoint schema")
    if state["adapter"]["class"] != "ValsOpenAIAdapter" or state["adapter"]["model"] != model:
        raise RuntimeError("Checkpoint model or adapter family differs from the requested restoration")
    workspace = checkpoint.parent / "workspace"
    if json.loads((workspace / "manifest.json").read_text()) != info["workspaceFiles"]:
        raise RuntimeError("Vals workspace manifest differs from observer receipt")
    events = [json.loads(line) for line in (parent / "trace/events.jsonl").read_text().splitlines()]
    http = [event for event in events if event.get("kind") == "http_attempt"]
    control = [event for event in events if event.get("kind") == "checkpoint" and event.get("checkpointSha256") == info["checkpointSha256"]]
    if len(control) != 1:
        raise RuntimeError("Cannot bind the snapshot to one native checkpoint event")
    selection_sequence = control[0]["seq"]
    following = [event for event in http if event["seq"] > selection_sequence]
    if not following:
        raise RuntimeError("No subsequent real Vals model request follows this checkpoint")
    request = following[0]
    if request["requestHeaders"]["values"].get("x-stainless-retry-count") not in ("0", 0):
        raise RuntimeError("The next request after checkpoint is not the logical first retry")
    raw_body, body = read_transport_body(parent, request)
    if hashlib.sha256(raw_body).hexdigest() != request["requestBody"]["sha256"]:
        raise RuntimeError("The subsequent Vals request body is damaged")
    if body.get("model") != model:
        raise RuntimeError("Parent next request uses a different model alias")
    if "temperature" in body or "top_p" in body or body.get("reasoning") != {"effort": "max", "summary": "auto"}:
        raise RuntimeError("Parent next request differs from the frozen Vals protocol")
    if body.get("instructions") != state["adapter"]["systemInstructions"]:
        raise RuntimeError("The parent next request and checkpoint system prompt differ")
    from harness_checkpoint import load_adapter_checkpoint
    from vals_v11_runtime import ValsOpenAIAdapter
    adapter, _, restored_checkpoint_sha = load_adapter_checkpoint(checkpoint, ValsOpenAIAdapter, expected_wire_input=body["input"])
    if restored_checkpoint_sha != info["checkpointSha256"]:
        raise RuntimeError("Vals checkpoint bytes differ from the observer receipt")
    if len(adapter._context) != len(state["adapter"]["context"]):
        raise RuntimeError("Native Vals context restoration lost an item")
    return {
        "profile": profile, "parent": parent, "receipt": receipt, "task": task,
        "checkpoint": checkpoint, "checkpointState": state,
        "checkpointInfo": info, "checkpointEvent": control[0],
        "workspace": workspace, "expectedRequest": request, "expectedBody": body,
        "expectedRequestSha256": request["requestBody"]["sha256"],
        "expectedFiles": {entry["path"]: entry["sha256"] for entry in info["workspaceFiles"]},
        "sourceKind": "native-adapter-and-tool-state-checkpoint",
    }


def restore_vals_workspace(snapshot, restored_root):
    from harness_checkpoint import atomic_bytes, owned_path
    restored_root = owned_path(restored_root)
    expected = json.loads((snapshot / "manifest.json").read_text())
    root_fallback = owned_path(snapshot / "contents")
    for entry in expected:
        relative = Path(entry["path"])
        if relative.is_absolute() or ".." in relative.parts or relative.parts[0] not in ("documents", "workspace", "output"):
            raise ValueError("Unsafe Vals snapshot path")
        source = root_fallback / entry["sha256"]
        data = source.read_bytes()
        if not source.is_file() or sha_file(source) != entry["sha256"] or len(data) != entry["bytes"]:
            raise RuntimeError("Vals workspace blob hash or size mismatch")
        dest = restored_root / relative
        if dest.exists() and dest.read_bytes() != data:
            raise RuntimeError("Recovered byte cannot overwrite a different restored input path")
        if not dest.exists():
            atomic_bytes(dest, data)
    return verify_restored_io(expected, restored_root)


def verify_restored_io(expected, actual_workspace):
    actual_workspace = Path(actual_workspace).resolve()
    actual = {}
    for path in actual_workspace.rglob("*"):
        if path.is_symlink():
            raise ValueError("Symlink found in restored Vals workspace")
        if path.is_file():
            relative = path.relative_to(actual_workspace)
            if relative.parts[0] in ("documents", "workspace", "output"):
                actual[str(relative)] = sha_file(path)
    hashes = {entry["path"]: entry["sha256"] for entry in expected}
    if actual != hashes:
        differences = {
            "missing": sorted(set(hashes) - set(actual)),
            "unexpectedWithinMounts": sorted(set(actual) - set(hashes)),
            "changed": sorted(path for path in set(actual) & set(hashes) if actual[path] != hashes[path]),
        }
        raise RuntimeError(f"Restored workspace differs from expected source snapshot: {differences}")
    return actual


def guard_first_request(original, expected_sha, receipt):
    def guarded(request, *, stream=False, **kwargs):
        index = receipt.get("requestCount", 0)
        if index:
            return original(request, stream=stream, **kwargs)
        data = request.content
        actual_sha = hashlib.sha256(data).hexdigest()
        receipt.update({
            "requestCount": 1,
            "expectedRequestSha256": expected_sha,
            "actualRequestSha256": actual_sha,
            "matches": actual_sha == expected_sha,
            "retryCount": request.headers.get("x-stainless-retry-count"),
            "stream": stream,
        })
        if actual_sha != expected_sha:
            raise RuntimeError("Recovered first request body differs from the native parent checkpoint")
        result = original(request, stream=stream, **kwargs)
        if inspect.isawaitable(result):
            close = getattr(result, "close", None)
            if callable(close):
                close()
            raise RuntimeError("First-request guard must return synchronously before the real sender")
        return result
    return guarded
