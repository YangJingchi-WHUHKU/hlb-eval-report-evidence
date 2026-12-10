import json
import time
from dataclasses import dataclass, field
from typing import Any

from lab_core.harness.tools import ToolExecutor


@dataclass
class ObservedToolExecutor:
    base: ToolExecutor
    records: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self):
        self._native_run_tool = self.base._run_tool
        self.base._run_tool = self._observe_once

    @property
    def finished(self):
        return self.base.finished

    @property
    def finish_summary(self):
        return self.base.finish_summary

    def __getattr__(self, name):
        return getattr(self.base, name)

    def _observe_once(self, tool_name: str, arguments: str | dict):
        started = time.monotonic()
        try:
            produced = self._native_run_tool(tool_name, arguments)
        except BaseException as error:
            self.records.append({"tool": tool_name, "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False), "errorType": type(error).__name__, "durationSeconds": time.monotonic() - started})
            raise
        raw = str(produced)
        metadata = {"tool": tool_name, "rawLength": len(raw)}
        metadata.update(getattr(produced, "observation", {}))
        self.records.append({"tool": tool_name, "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False), "raw": raw, "visible": None, "durationSeconds": time.monotonic() - started, "beforeCapMetadata": metadata})
        return produced

    def execute(self, tool_name: str, arguments: str | dict) -> str:
        started = time.monotonic()
        before = len(self.records)
        visible = self.base.execute(tool_name, arguments)
        if len(self.records) != before + 1:
            raise RuntimeError("Observed executor did not execute each tool exactly once")
        record = self.records[-1]
        record["visible"] = visible
        record["durationSeconds"] = max(record["durationSeconds"], time.monotonic() - started)
        metadata = {**record["beforeCapMetadata"], "durationSeconds": record["durationSeconds"]}
        if hasattr(visible, "observation"):
            visible.observation = {**metadata, "beforeCapMetadata": metadata, **visible.observation}
            return visible
        return ObservedToolValue(visible, {"raw": record["raw"], "durationSeconds": record["durationSeconds"], "beforeCapMetadata": metadata})


class ObservedToolValue(str):
    def __new__(cls, value: str, observation: dict[str, Any]):
        obj = super().__new__(cls, value)
        obj.observation = observation
        return obj


TOOL_STATE_FIELDS = (
    "finished", "finish_summary", "files_read", "files_written", "files_edited",
    "bash_command_count", "glob_count", "grep_count", "_finish_gate_rejections",
    "enable_finish", "shell_timeout", "max_result_chars", "image_reads", "image_support", "expand_paths",
)


def dump_tool_state(executor) -> dict[str, Any]:
    base = getattr(executor, "base", executor)
    return {name: getattr(base, name) for name in TOOL_STATE_FIELDS if hasattr(base, name)}


def restore_tool_state(executor, state) -> None:
    base = getattr(executor, "base", executor)
    for name, value in state.items():
        if hasattr(base, name):
            setattr(base, name, value)
