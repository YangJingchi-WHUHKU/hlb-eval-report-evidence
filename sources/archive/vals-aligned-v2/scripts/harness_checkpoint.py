import hashlib
import inspect
import json
import math
import os
import uuid
from pathlib import Path

from openai.types.responses.response_output_item import ResponseOutputItem
from pydantic import BaseModel, TypeAdapter

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_ITEM_ADAPTER = TypeAdapter(ResponseOutputItem)
TOOL_STATE_FIELDS = (
    "finished", "finish_summary", "files_read", "files_written", "files_edited",
    "bash_command_count", "glob_count", "grep_count", "_finish_gate_rejections",
    "shell_timeout", "enable_finish", "result_cap_hits", "image_reads", "result_character_cap",
)


def canonicalize(value):
    if hasattr(value, "model_dump"):
        return canonicalize(value.model_dump(mode="json", by_alias=True))
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite numeric values cannot be a complete checkpoint")
        return value
    if isinstance(value, list | tuple):
        return [canonicalize(item) for item in value]
    if isinstance(value, dict):
        return {key: canonicalize(item) for key, item in value.items()}
    raise TypeError(f"Unsupported native checkpoint value: {type(value).__name__}")


def canonical_json(value):
    return json.dumps(canonicalize(value), ensure_ascii=False, separators=(",", ":"))


def sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


def owned_path(path):
    path = path.resolve()
    if not path.is_relative_to(ROOT):
        raise ValueError("Checkpoint artifacts must remain in the project directory")
    return path


def atomic_bytes(path, data):
    path = owned_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(path.name + ".pending")
    with pending.open("xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(pending, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def dump_context_item(item):
    kind = "sdk-item" if hasattr(item, "model_dump") else "mapping"
    if kind == "sdk-item":
        rendered = item.model_dump(mode="json", by_alias=True, exclude_none=True)
        try:
            OUTPUT_ITEM_ADAPTER.validate_python(rendered)
        except Exception as error:
            raise ValueError("Cannot certify this native SDK context item for replay") from error
        return {"kind": kind, "payload": canonicalize(rendered)}
    elif not isinstance(item, dict):
        raise TypeError(f"Unsupported context item: {type(item).__name__}")
    return {"kind": kind, "payload": canonicalize(item)}


def without_nulls(value):
    if isinstance(value, dict):
        return {key: without_nulls(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [without_nulls(item) for item in value]
    return value


def restore_sdk_field_presence(value, payload, wire_item=None):
    if isinstance(value, BaseModel) and isinstance(payload, dict):
        value.__pydantic_fields_set__.intersection_update(payload)
        declared_keys = {key for name, field in type(value).model_fields.items() for key in (name, field.alias)}
        if isinstance(wire_item, dict):
            extras = {key: item for key, item in wire_item.items() if key not in declared_keys}
            if extras:
                if type(value).model_config.get("extra") != "allow":
                    raise ValueError("SDK schema rejects wire fields that are present in the native parent request")
                if not isinstance(value.__pydantic_extra__, dict):
                    value.__pydantic_extra__ = {}
                value.__pydantic_extra__.update(extras)
        for name, field in type(value).model_fields.items():
            field_keys = (name, field.alias)
            if wire_item is not None:
                if not isinstance(wire_item, dict):
                    raise ValueError("Native SDK item and parent wire item have different shapes")
                supplied_keys = [key for key in field_keys if key in wire_item]
                value.__pydantic_fields_set__.update(name for key in supplied_keys)
            for key in field_keys:
                if key in payload:
                    child_wire = wire_item.get(key) if isinstance(wire_item, dict) else None
                    restore_sdk_field_presence(getattr(value, name, None), payload[key], child_wire)
                    break
    elif isinstance(value, list) and isinstance(payload, list) and len(value) == len(payload):
        if wire_item is not None and (not isinstance(wire_item, list) or len(wire_item) != len(payload)):
            raise ValueError("Nested SDK content differs from parent wire content")
        for index, (child, raw) in enumerate(zip(value, payload)):
            restore_sdk_field_presence(child, raw, wire_item[index] if wire_item is not None else None)


def load_context_item(item, wire_item=None):
    if item["kind"] == "mapping":
        if wire_item is not None and canonicalize(item["payload"]) != canonicalize(wire_item):
            raise ValueError("Native mapping differs from the parent's real request")
        return item["payload"]
    if item["kind"] == "sdk-item":
        if wire_item is not None and canonicalize(without_nulls(wire_item)) != canonicalize(item["payload"]):
            raise ValueError("Saved SDK content differs from the parent's real request beyond nullable-field presence")
        value = OUTPUT_ITEM_ADAPTER.validate_python(item["payload"])
        restore_sdk_field_presence(value, item["payload"], wire_item)
        serialized = OUTPUT_ITEM_ADAPTER.dump_python(value, by_alias=True, exclude_unset=True, warnings=False)
        if canonicalize(without_nulls(serialized)) != item["payload"]:
            raise ValueError("SDK item cannot reproduce its saved native context serialization")
        if wire_item is not None and canonicalize(serialized) != canonicalize(wire_item):
            raise ValueError("Native SDK wire-field restoration does not match the parent request")
        return value
    raise ValueError("Unknown context item kind")


def dump_checkpoint(adapter, tool_executor, messages, root, metadata):
    state = {
        "schema": "lab-native-harness-checkpoint/v1",
        "checkpointId": uuid.uuid4().hex,
        "boundary": "after-tool-result",
        "adapter": {
            "class": type(adapter).__name__,
            "model": adapter.model,
            "temperature": adapter.temperature,
            "reasoningEffort": adapter.reasoning_effort,
            "maxTokens": adapter.max_tokens,
            "systemInstructions": adapter._system_instructions,
            "context": [dump_context_item(item) for item in adapter._context],
        },
        "messages": canonicalize(messages),
        "toolState": {
            field: canonicalize(getattr(tool_executor, field))
            for field in TOOL_STATE_FIELDS if hasattr(tool_executor, field)
        },
        "extensionState": {
            key: canonicalize(getattr(adapter, key)) for key in ("_finish_nudged",) if hasattr(adapter, key)
        },
        "metadata": canonicalize(metadata),
    }
    raw = canonical_json(state).encode()
    target = owned_path(root) / "checkpoint.json"
    atomic_bytes(target, raw)
    return {"checkpoint": target, "checkpointId": state["checkpointId"], "sha256": sha_bytes(raw), "bytes": len(raw)}


def load_adapter_checkpoint(checkpoint, adapter_class, expected_wire_input=None):
    raw = owned_path(checkpoint).read_bytes()
    state = json.loads(raw)
    if state.get("schema") != "lab-native-harness-checkpoint/v1" or state.get("boundary") != "after-tool-result":
        raise ValueError("Checkpoint is not a verified after-tool-result boundary")
    profile = state["adapter"]
    adapter = adapter_class(
        model=profile["model"],
        temperature=profile["temperature"],
        reasoning_effort=profile["reasoningEffort"],
    )
    adapter.max_tokens = profile["maxTokens"]
    adapter._system_instructions = profile["systemInstructions"]
    for key, value in state["extensionState"].items():
        setattr(adapter, key, value)
    if expected_wire_input is not None and len(expected_wire_input) != len(profile["context"]):
        raise ValueError("Parent request context length differs from this checkpoint")
    adapter._context = [
        load_context_item(item, expected_wire_input[index] if expected_wire_input is not None else None)
        for index, item in enumerate(profile["context"])
    ]
    return adapter, state, sha_bytes(raw)


def restore_tool_state(tool_executor, state):
    base = getattr(tool_executor, "base", tool_executor)
    for field, value in state.items():
        target = base if hasattr(base, field) else tool_executor
        setattr(target, field, value)
    return tool_executor


def append_event(path, event):
    path = owned_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = canonical_json(event).encode() + b"\n"
    with path.open("ab") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    return {"eventFile": path, "sha256": sha_bytes(payload)}


def record_tool_execution(executor, name, arguments, path, seq, parent_id):
    original_execute = executor.execute
    parameters = inspect.signature(original_execute).parameters
    if len(parameters) == 2:
        bound_execute = original_execute
        def original_execute(arguments):
            return bound_execute(name, arguments)
    elif len(parameters) != 1:
        raise TypeError("Unsupported tool executor signature for exact observation")
    try:
        observed = original_execute(arguments)
    except Exception as error:
        append_event(path, {
            "seq": seq, "type": "tool_call", "toolName": name, "parent": parent_id,
            "argumentsText": arguments, "status": "failed", "errorType": type(error).__name__,
            "errorMessage": str(error),
        })
        raise
    append_event(path, {
        "seq": seq, "type": "tool_call", "toolName": name, "parent": parent_id,
        "argumentsText": arguments, "status": "returned",
        "outputObservedByModel": canonicalize(observed), "returnType": type(observed).__name__,
    })
    return observed


def save_workspace(workspace, destination, *, allowed_source_roots=None):
    destination = owned_path(destination)
    workspace = Path(workspace).resolve()
    if allowed_source_roots is None:
        workspace = owned_path(workspace)
    elif not any(workspace.is_relative_to(Path(source).resolve()) for source in allowed_source_roots):
        raise ValueError("Snapshot source is outside the explicitly authorized input roots")
    if not workspace.is_dir():
        raise ValueError("Workspace does not exist")
    entries = []
    destination.mkdir(parents=True, exist_ok=True)
    for path in sorted(workspace.rglob("*")):
        relative = path.relative_to(workspace)
        if path.is_symlink():
            raise ValueError("Symlinks need an explicit checkpoint policy, not silent omission")
        if path.is_file():
            data = path.read_bytes()
            digest = sha_bytes(data)
            target = destination / "contents" / digest
            if target.exists() and (target.read_bytes() != data):
                raise ValueError(f"Existing workspace blob differs from its name: {target.name}")
            if not target.exists():
                atomic_bytes(target, data)
            entries.append({"path": str(relative), "sha256": digest, "bytes": len(data)})
    atomic_bytes(destination / "manifest.json", canonical_json(entries).encode())
    return entries


def restore_workspace(destination, workspace, *, allowed_checkpoint_roots=None):
    destination = Path(destination).resolve()
    if allowed_checkpoint_roots is None:
        destination = owned_path(destination)
    elif not any(destination.is_relative_to(Path(source).resolve()) for source in allowed_checkpoint_roots):
        raise ValueError("Checkpoint source is outside the explicitly authorized input roots")
    workspace = owned_path(workspace)
    entries = json.loads((destination / "manifest.json").read_text())
    expected = {entry["path"] for entry in entries}
    if workspace.exists():
        for path in workspace.rglob("*"):
            if path.is_symlink():
                raise ValueError("Refusing to restore across a symlink")
            if path.is_file() and str(path.relative_to(workspace)) not in expected:
                raise ValueError("Target workspace contains files outside the checkpoint; clean it explicitly or choose a new directory")
    for entry in entries:
        if Path(entry["path"]).is_absolute() or ".." in Path(entry["path"]).parts:
            raise ValueError("Unsafe snapshot path")
        source = destination / "contents" / entry["sha256"]
        data = source.read_bytes()
        if len(data) != entry["bytes"] or sha_bytes(data) != entry["sha256"]:
            raise ValueError("Checkpoint content hash mismatch")
        target = workspace / entry["path"]
        assert target.is_relative_to(workspace)
        atomic_bytes(target, data)
    return entries
