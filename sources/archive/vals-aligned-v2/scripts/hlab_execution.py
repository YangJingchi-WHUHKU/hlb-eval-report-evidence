import base64
import hashlib
import json
import os
import shutil
import signal
from pathlib import Path

from harness_checkpoint import atomic_bytes, restore_workspace, save_workspace
from request_trace import RequestRecorder


def observation_json_default(value):
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, bytes):
        return {
            "encoding": "base64", "base64": base64.b64encode(value).decode("ascii"),
            "bytes": len(value), "sha256": hashlib.sha256(value).hexdigest(),
        }
    raise TypeError(f"Unsupported observation value: {type(value).__name__}")


def normalized_request(raw):
    return json.dumps(json.loads(raw), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def file_inventory(directory):
    return [
        {"path": str(path.relative_to(directory)), "bytes": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        for path in sorted(directory.rglob("*")) if path.is_file()
    ]


def next_logical_request(parent, query_count):
    next_group = query_count + 1
    groups = []
    for line in (parent / "trace/events.jsonl").read_text().splitlines():
        event = json.loads(line)
        if event.get("kind") != "http_attempt":
            continue
        if event["requestHeaders"]["values"].get("x-stainless-retry-count") in ("0", 0, None):
            groups.append(event)
        elif not groups:
            raise ValueError("Retry has no preceding SDK attempt")
    if len(groups) < next_group:
        raise ValueError("Selected checkpoint has no recorded parent continuation request")
    event = groups[query_count]
    blob = json.loads((parent / event["requestBody"]["path"]).read_text())
    source = parent / event["requestBody"]["path"]
    if hashlib.sha256(source.read_bytes()).hexdigest() != event["requestBody"]["sha256"]:
        raise ValueError("Parent continuation bytes are damaged")
    return event, blob


class AttemptObservation:
    def __init__(self, adapter, executor, run_dir, workspace, output, metadata, *, kill_after_first_checkpoint=False, keep_last_checkpoints=None):
        self.adapter = adapter
        self.executor = executor
        self.run_dir = run_dir
        self.workspace = workspace
        self.output = output
        self.kill_after_first_checkpoint = kill_after_first_checkpoint
        self.keep_last_checkpoints = keep_last_checkpoints
        # Pass the absolute trace path so RequestRecorder writes inside run_dir/trace
        # even when execution_root is a subdirectory under ROOT (e.g. runs/vals-aligned-v2).
        # Pathlib's `(ROOT / attempt_dir)` keeps an absolute path unchanged, while
        # owned_path() in harness_checkpoint still enforces that trace stays inside ROOT.
        self.recorder = RequestRecorder(str((run_dir / "trace").resolve()), metadata)
        self.checkpoints = []

    def __call__(self, kind, payload):
        if kind == "typed_checkpoint":
            if self.adapter._calls or self.adapter.last_query_result is not None:
                self.recorder.event("unsafe_checkpoint_rejected", **payload)
                return
            if payload["lastQueryIndex"] < 0:
                return
            ordinal = len(self.checkpoints) + 1
            directory = self.run_dir / "checkpoints" / f"{ordinal:04d}"
            self.adapter._save_checkpoint(directory, last_query_index=payload["lastQueryIndex"], tool_executor=self.executor)
            files = {
                "workspace": save_workspace(self.workspace, directory / "workspace"),
                "output": save_workspace(self.output, directory / "output"),
            }
            for name, entries in files.items():
                manifest_path = directory / name / "manifest.json"
                if json.loads(manifest_path.read_text()) != entries:
                    raise RuntimeError(f"Cannot certify {name} workspace snapshot")
            query_count = json.loads((directory / "state.json").read_text())["queryCount"]
            raw_request = self.adapter.next_request_bytes()
            (directory / "next_request.json").write_bytes(raw_request)
            record = {
                "checkpoint": ordinal,
                "directory": str(directory.relative_to(self.run_dir)),
                "queryCount": query_count,
                "expectedRequestSha256": hashlib.sha256(raw_request).hexdigest(),
                "reconstructedNormalizedRequestSha256": hashlib.sha256(normalized_request(raw_request).encode()).hexdigest(),
                "expectedRequestSha256Status": "reconstructed diagnostic, not actual parent wire",
                "stateSha256": hashlib.sha256((directory / "state.json").read_bytes()).hexdigest(),
                "historySha256": hashlib.sha256((directory / "history.json").read_bytes()).hexdigest(),
                "files": files,
                "toolState": json.loads((directory / "state.json").read_text())["toolState"],
                "toolRecords": self.executor.records,
            }
            record["seq"] = self.recorder.seq + 1
            atomic_bytes(directory / "observation.json", (json.dumps(record, ensure_ascii=False, indent=2, default=observation_json_default) + "\n").encode())
            self.checkpoints.append(record)
            self.recorder.event("vals_checkpoint", **record)
            if self.keep_last_checkpoints is not None and self.keep_last_checkpoints >= 1:
                self._prune_old_checkpoints(ordinal)
            if self.kill_after_first_checkpoint:
                self.recorder.requestGuard = self._capture_parent_request
        else:
            self.recorder.event("vals_" + kind, **payload)

    def _prune_old_checkpoints(self, current_ordinal):
        # Always preserve checkpoint 0001 (canonical first-boundary recovery proof)
        # plus the latest `keep_last_checkpoints` checkpoints so disk usage stays bounded
        # on long multi-turn runs (prevents O(T^2) state.json disk growth).
        keep = {1} | set(range(max(1, current_ordinal - self.keep_last_checkpoints + 1), current_ordinal + 1))
        ckpt_root = self.run_dir / "checkpoints"
        if not ckpt_root.is_dir():
            return
        for child in ckpt_root.iterdir():
            if child.is_dir() and child.name.isdigit() and int(child.name) not in keep:
                shutil.rmtree(child, ignore_errors=True)

    def _capture_parent_request(self, request, *, stream=False, **kwargs):
        selection = self.checkpoints[0]
        directory = self.run_dir / selection["directory"]
        raw = request.content
        atomic_bytes(directory / "parent_next_wire.json", raw)
        selection["capturedWireSha256"] = hashlib.sha256(raw).hexdigest()
        selection["capturedWireBytes"] = len(raw)
        selection["capturedNormalizedSha256"] = hashlib.sha256(normalized_request(raw).encode()).hexdigest()
        atomic_bytes(directory / "observation.json", (json.dumps(selection, ensure_ascii=False, indent=2) + "\n").encode())
        self.recorder.event("parent_wire_captured", checkpoint=selection["checkpoint"], capturedWireSha256=selection["capturedWireSha256"], modelSendingAllowed=False)
        os.kill(os.getpid(), signal.SIGKILL)


def prepare_recovery(work_root, profile, args):
    parent = (work_root / args.resume_parent).resolve()
    if not parent.is_relative_to(work_root.resolve()):
        raise ValueError("Recovery parent is outside the work root")
    receipt = json.loads((parent / "receipt.json").read_text())
    if receipt["kind"] != "vals-primary" or receipt["task"] != args.task or receipt["model"] != args.model or receipt["profile"] != profile:
        raise ValueError("Recovery parent, task, model, or frozen profile differs")
    checkpoints = sorted((parent / "checkpoints").glob("*/observation.json"))
    if not checkpoints:
        raise ValueError("No safe tool-paired checkpoint exists")
    selection = json.loads(checkpoints[0].read_text())
    state = json.loads((parent / selection["directory"] / "state.json").read_text())
    history_path = parent / selection["directory"] / "history.json"
    if not history_path.is_file() or history_path.is_symlink() or hashlib.sha256(history_path.read_bytes()).hexdigest() != selection["historySha256"]:
        raise ValueError("Serialized history bytes differ from the checkpoint")
    if receipt["profile"] != profile or selection["stateSha256"] != hashlib.sha256((parent / selection["directory"] / "state.json").read_bytes()).hexdigest() or state["queryCount"] != selection["queryCount"]:
        raise ValueError("Checkpoint identity is not reproducible")
    request_path = parent / selection["directory"] / "parent_next_wire.json"
    if not request_path.is_file() or request_path.is_symlink():
        raise ValueError("An actual parent continuation wire payload is required")
    raw_request = request_path.read_bytes()
    if hashlib.sha256(raw_request).hexdigest() != selection["capturedWireSha256"]:
        raise ValueError("Checkpoint continuation bytes are damaged")
    blob = json.loads(raw_request)
    for name in ("workspace", "output"):
        saved = json.loads((parent / selection["directory"] / name / "manifest.json").read_text())
        if saved != selection["files"][name]:
            raise ValueError(f"Checkpoint {name} manifest differs")
    key = parent / "private/history.key"
    if not key.is_file() or key.is_symlink():
        raise ValueError("Parent history integrity key is missing")
    if selection.get("seq") is None:
        boundaries = []
        for line in (parent / "trace/events.jsonl").read_text().splitlines():
            if not line:
                continue
            event = json.loads(line)
            if event.get("kind") == "vals_checkpoint" and event.get("checkpoint") == selection["checkpoint"] and event.get("stateSha256") == selection["stateSha256"] and event.get("historySha256") == selection["historySha256"]:
                boundaries.append(event)
        if len(boundaries) != 1 or type(boundaries[0].get("seq")) is not int:
            raise ValueError("Cannot bind the checkpoint to one native event sequence")
        selection["seq"] = boundaries[0]["seq"]
    return {"parent": parent, "selection": selection, "expectedBody": blob, "expectedSha256": selection["capturedWireSha256"], "historySecret": key.read_bytes()}


def make_first_request_guard(recorder, receipt, expected_sha256):
    def first_request(request, *, stream=False, **kwargs):
        actual = hashlib.sha256(request.content).hexdigest()
        receipt["resume"]["actualFirstRequestSha256"] = actual
        if actual != expected_sha256:
            raise RuntimeError(f"Recovered next wire bytes differ from the parent: actual={actual}, expected={expected_sha256}")
        receipt["resume"]["rawRequestBytesAlsoMatch"] = True
        recorder.requestGuard = None
    return first_request


def restore_checkpoint_files(parent, selection, workspace, output):
    for name, destination in (("workspace", workspace), ("output", output)):
        entries = restore_workspace(parent / selection["directory"] / name, destination)
        if entries != selection["files"][name]:
            raise ValueError(f"Restored {name} differs from the certifying checkpoint")
