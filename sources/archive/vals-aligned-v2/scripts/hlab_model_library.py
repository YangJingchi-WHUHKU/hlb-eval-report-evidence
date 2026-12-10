import asyncio
import inspect
import json
import os
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from lab_core.harness.adapters.base import ModelAdapter, ModelResponse, ToolCall as HarveyToolCall
from openai import AsyncOpenAI
from model_library.providers.openai.openai import OpenAIModel
from model_library.utils import default_httpx_client
from model_library import raw_model
from model_library.agent.metadata import AgentTurn, CompactionSummary, ToolCallRecord, ToolOutput
from hlab_compaction import CompactionController
from hlab_observation import dump_tool_state, restore_tool_state
from model_library.agent.config import HistoryCompaction
from model_library.base import LLM, LLMConfig
from openai._models import FinalRequestOptions
from model_library.exceptions import MaxContextWindowExceededError
from model_library.base.input import SystemInput, TextInput, ToolBody, ToolCall, ToolDefinition, ToolResult
from model_library.base.output import QueryResult


class CompatibleOpenAIModel(OpenAIModel):
    def __init__(self, *, config: LLMConfig, **kwargs):
        self._hlab_api_key = config.custom_api_key.get_secret_value() if config.custom_api_key is not None else None
        super().__init__(config=config, **kwargs)

    def _get_default_api_key(self):
        if self._hlab_api_key is not None:
            return self._hlab_api_key
        return super()._get_default_api_key()

    def get_client(self, api_key=None, base_url=None):
        if not self.has_client():
            if api_key is None:
                api_key = self._get_default_api_key()
            assert api_key
            client = AsyncOpenAI(
                api_key=api_key,
                base_url=base_url,
                http_client=default_httpx_client(),
                max_retries=3,
            )
            self.assign_client(client)
        return super().get_client()


class ModelLibraryAdapter(ModelAdapter):
    def __init__(
        self,
        model: str,
        config: LLMConfig,
        *,
        temperature: float = 0.0,
        reasoning_effort: str | None = None,
        model_factory: Callable[..., LLM] = raw_model,
        compaction: HistoryCompaction | None = None,
        compaction_directory: Path | None = None,
        finish_nudge: str | None = None,
        history_secret: bytes | None = None,
        history_secret_path: Path | None = None,
        observer: Callable[[str, dict[str, Any]], None] | None = None,
        max_tokens: int = 128000,
    ):
        super().__init__(model, temperature, reasoning_effort)
        self.max_tokens = max_tokens
        self.config = config if config.max_tokens is not None else config.model_copy(update={"max_tokens": max_tokens})
        if history_secret_path is not None:
            if history_secret is not None:
                raise ValueError("Use either history_secret or history_secret_path, not both")
            history_secret_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if history_secret_path.exists():
                history_secret = history_secret_path.read_bytes()
            else:
                history_secret = secrets.token_bytes(32)
                with history_secret_path.open("xb") as handle:
                    handle.write(history_secret)
                history_secret_path.chmod(0o600)
        elif os.environ.get("HLAB_HISTORY_SECRET") and history_secret is None:
            history_secret = bytes.fromhex(os.environ["HLAB_HISTORY_SECRET"])
        self.history_secret = history_secret or secrets.token_bytes(32)
        self.observer = observer
        self._history: list[Any] = []
        self._system_text = ""
        self._calls: dict[str, ToolCall] = {}
        self._completed_turns: list[AgentTurn] = []
        self._query_count = 0
        self._query_started_at = 0.0
        self._closed = False
        self._loop_ready = threading.Event()
        self._worker = threading.Thread(target=self._run_loop, name=f"hlab-{model}", daemon=True)
        self._worker.start()
        self._loop_ready.wait()
        self._llm = self._run(self._create_model(model_factory, config))
        self.last_query_result: QueryResult | None = None
        self._compaction = CompactionController(self)
        self._compaction.configure(compaction, compaction_directory)
        self.finish_nudge = finish_nudge
        self._nudged = False
        self._tool_executor = None
        self._typed_tools = []

    def _run_loop(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._loop_ready.set()
        self._loop.run_forever()

    def _run(self, awaitable):
        if self._closed:
            close = getattr(awaitable, "close", None)
            if close is not None:
                close()
            raise RuntimeError("Adapter is closed")
        future = asyncio.run_coroutine_threadsafe(awaitable, self._loop)
        return future.result()

    async def _create_model(self, factory, config):
        name = self.model if "/" in self.model else f"openai/{self.model}"
        if factory is raw_model and name.startswith("openai/"):
            return CompatibleOpenAIModel(
                model_name=name.removeprefix("openai/"), provider="openai", config=self.config.model_copy(update={"native": True})
            )
        model = factory(name, config=self.config)
        if inspect.isawaitable(model):
            model = await model
        return model

    def make_system_message(self, content: str) -> dict:
        if self._system_text and self._system_text != content:
            raise ValueError("SystemInput is fixed for this attempt")
        self._system_text = content
        return {"role": "system", "content": content}

    def make_user_message(self, content: str) -> dict:
        return {"role": "user", "content": content}

    def make_tool_result_messages(self, results: list[tuple[str, Any]]) -> list[dict]:
        if not self.last_query_result:
            raise RuntimeError("Tool results require an actual model response first")
        result_ids = [call_id for call_id, _ in results]
        if len(result_ids) != len(set(result_ids)) or set(result_ids) != set(self._calls):
            raise ValueError("Tool results must cover every pending call exactly once")
        prepared = []
        for call_id, result in results:
            call = self._calls[call_id]
            if isinstance(result, tuple) and len(result) == 2 and result[0] == "image":
                result = result[1]
            raw_observation = getattr(result, "observation", {})
            metadata = raw_observation.get("beforeCapMetadata", raw_observation)
            elapsed = metadata.get("durationSeconds", raw_observation.get("durationSeconds", 0.0))
            display_result = result
            converted_metadata = dict(metadata)
            if metadata.get("kind") == "image":
                result = [self._run(self._llm.parse_image(metadata["file"]))]
                converted_metadata["file"] = {
                    "mime": metadata["file"].mime,
                    "name": metadata["file"].name,
                    "base64Length": len(metadata["file"].base64),
                }
            prepared.append((call, result, display_result, converted_metadata, elapsed))
        records = []
        messages = []
        for call, result, display_result, metadata, elapsed in prepared:
            call = self._calls.pop(call.id)
            self._history.append(ToolResult(tool_call=call, result=result))
            self._record("tool_result", {"callId": call.id, "result": str(display_result), "observation": metadata})
            records.append(
                ToolCallRecord(
                    tool_call=call,
                    tool_output=ToolOutput(output=str(display_result), done=call.name == "finish"),
                    duration_seconds=elapsed,
                )
            )
            messages.append({"type": "function_call_output", "call_id": call.id, "output": display_result})
        if self.last_query_result is not None:
            self._completed_turns.append(
                AgentTurn(
                    query_result=self.last_query_result,
                    tool_call_records=records,
                    duration_seconds=max(0.0, time.monotonic() - self._query_started_at),
                )
            )
            self.last_query_result = None
        self._save_checkpoint_state()
        return messages

    def chat(self, messages: list[dict], tools: list[dict]) -> ModelResponse:
        new_input = self._initialize_input(messages)
        definitions = [
            ToolDefinition(
                name=tool["name"],
                body=ToolBody(
                    name=tool["name"],
                    description=tool["description"],
                    properties=tool["parameters"].get("properties", {}),
                    required=tool["parameters"].get("required", []),
                    kwargs={"additional_properties": tool["parameters"].get("additionalProperties", False)},
                ),
            )
            for tool in tools
        ]
        self._typed_tools = definitions
        self._query_started_at = time.monotonic()
        self._run(self._compaction.before_query())
        try:
            result = self._run(
                self._llm.query(input=new_input, history=self._history, tools=definitions, question_id=self.model)
            )
        except MaxContextWindowExceededError:
            self._run(self._compaction.on_context_overflow())
            result = self._run(
                self._llm.query(input=new_input, history=self._history, tools=definitions, question_id=self.model)
            )
        self.last_query_result = result
        self._history = list(result.history)
        self._query_count += 1
        tool_calls = []
        for call in result.tool_calls:
            if not call.id:
                raise ValueError("Provider returned a tool call with an empty id")
            if call.id in self._calls:
                raise ValueError(f"Duplicate native tool-call id: {call.id}")
            arguments = call.args if isinstance(call.args, str) else json.dumps(call.args, ensure_ascii=False, separators=(",", ":"))
            self._calls[call.id] = call
            tool_calls.append(HarveyToolCall(id=call.id, name=call.name, arguments=arguments))
        metadata = result.metadata
        self._record(
            "query_result",
            {
                "query": self._query_count,
                "toolCalls": [call.id for call in result.tool_calls],
                "historyItems": len(self._history),
                "metadata": metadata.model_dump(mode="json"),
            },
        )
        response = ModelResponse(
            message={"role": "assistant", "output": [self._display_item(item) for item in self._history[-1:]]},
            tool_calls=tool_calls,
            text=result.output_text or "",
            input_tokens=metadata.total_input_tokens,
            output_tokens=metadata.total_output_tokens,
            finish_reason=result.finish_reason.reason.value,
            stop_reason=result.finish_reason.raw,
        )
        if (
            self.finish_nudge
            and not self._nudged
            and not tool_calls
            and not self._calls
            and not getattr(self._tool_executor, "finished", False)
        ):
            self._nudged = True
            self._history.append(TextInput(text=self.finish_nudge))
            self._record("finish_nudge", {"variant": "local-nudge-v1", "turn": self._query_count, "originalNoToolResponse": response.text})
            return self.chat(messages, tools)
        return response

    def _initialize_input(self, messages) -> list[Any]:
        if self._history:
            return []
        inputs: list[Any] = [SystemInput(text=self._system_text)]
        for message in messages:
            if message.get("role") == "user":
                inputs.append(TextInput(text=message["content"]))
        return inputs

    def _display_item(self, item):
        if hasattr(item, "model_dump"):
            return item.model_dump(mode="json")
        return str(item)

    def _record(self, kind, payload):
        if self.observer is not None:
            self.observer(kind, payload)

    def _save_checkpoint_state(self):
        self._record(
            "typed_checkpoint",
            {
                "historyCount": len(self._history),
                "completedTurns": len(self._completed_turns),
                "lastQueryIndex": len(self._completed_turns) - 1,
            },
        )

    def bind_tool_executor(self, executor):
        self._tool_executor = executor

    def next_request_bytes(self) -> bytes:
        if self._calls or self.last_query_result is not None or not self._typed_tools:
            raise RuntimeError("Next request can only be prepared at a tool-paired checkpoint")
        body = self._run(self._llm.build_body(self._history, tools=self._typed_tools))
        body["stream"] = self._llm.stream_completions
        options = FinalRequestOptions.construct(method="post", url="/chat/completions", max_retries=3, json_data=body)
        client = self._llm.get_client()
        if inspect.isawaitable(client):
            client = self._run(client)
        return client._build_request(options).content

    def _save_checkpoint(self, directory: Path, *, last_query_index: int | None = None, tool_executor=None):
        if self._calls or self.last_query_result is not None:
            raise RuntimeError("Checkpoint is allowed only after every tool result is paired")
        directory = directory.resolve()
        allowed_root = Path(os.environ.get("HLAB_CHECKPOINT_ROOT", str(Path.cwd()))).resolve()
        if not directory.is_relative_to(allowed_root):
            raise ValueError("Checkpoints must stay inside the project directory")
        directory.mkdir(parents=True, exist_ok=True)
        if (directory / "history.json").exists():
            raise FileExistsError(f"Refusing to overwrite checkpoint {directory}")
        if tool_executor is not None:
            self.bind_tool_executor(tool_executor)
        history = LLM.serialize_input(self._history, secret=self.history_secret)
        (directory / "history.json").write_text(history)
        if self._compaction.config is not None and Path(self._compaction.output_dir).exists():
            import shutil
            sources = list(Path(self._compaction.output_dir).rglob("*"))
            if any(path.is_symlink() for path in sources):
                raise ValueError("Refusing to copy a compaction symlink")
            shutil.copytree(self._compaction.output_dir, directory / "compaction", dirs_exist_ok=True)
        metadata = {
            "model": self.model,
            "systemText": self._system_text,
            "queryCount": self._query_count,
            "completedTurns": len(self._completed_turns),
            "lastQueryIndex": last_query_index,
            "nudged": self._nudged,
            "compaction": self._compaction.config.model_dump(mode="json") if self._compaction.config is not None else None,
            "compactionState": dict(self._compaction.state),
            "compactionSummaries": [summary.model_dump(mode="json") for summary in self._compaction.summaries],
            "toolState": dump_tool_state(self._tool_executor) if self._tool_executor is not None else None,
            "turns": [turn.model_dump(mode="json") for turn in self._completed_turns],
        }
        (directory / "state.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n")
        return history

    def restore_serialized_history(self, data: str | bytes | Path):
        if self._query_count:
            raise RuntimeError("Refusing to restore over an already-used adapter")
        self._history = LLM.deserialize_input(data, secret=self.history_secret)

    def restore_checkpoint(self, directory: Path, tool_executor=None, compaction_directory: Path | None = None):
        if self._calls or self.last_query_result is not None:
            raise RuntimeError("Refusing to restore over unfinished calls")
        metadata = json.loads((directory / "state.json").read_text())
        self.restore_serialized_history(directory / "history.json")
        self._completed_turns = [AgentTurn.model_validate(turn) for turn in metadata["turns"]]
        self._query_count = metadata["queryCount"]
        self._system_text = metadata["systemText"]
        self._nudged = metadata.get("nudged", False)
        if self._nudged and metadata["completedTurns"] < 1:
            raise RuntimeError("Checkpoint records a nudge without a completed tool-paired turn")
        if metadata.get("compaction") is not None:
            continuation = compaction_directory or directory / "subsequent"
            if (directory / "compaction").is_dir():
                import shutil
                if any(path.is_symlink() for path in (directory / "compaction").rglob("*")):
                    raise ValueError("Refusing to restore a compaction symlink")
                shutil.copytree(directory / "compaction", continuation, dirs_exist_ok=True)
            self._compaction.configure(HistoryCompaction.model_validate(metadata["compaction"]), continuation)
        self._compaction.state.update(metadata.get("compactionState", {}))
        self._compaction.summaries.extend(CompactionSummary.model_validate(item) for item in metadata.get("compactionSummaries", []))
        if metadata.get("toolState") is not None:
            if tool_executor is None:
                tool_executor = self._tool_executor
            if tool_executor is None:
                raise ValueError("The recorded tool executor must be restored explicitly")
            restore_tool_state(tool_executor, metadata["toolState"])
            self.bind_tool_executor(tool_executor)
        return metadata

    def latest_turn(self) -> AgentTurn | None:
        return self._completed_turns[-1] if self._completed_turns else None

    def attach_client(self, recorder):
        async def attach():
            client = self._llm.get_client()
            if inspect.isawaitable(client):
                client = await client
            return recorder.attach(client)
        return self._run(attach())

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._worker.join(timeout=10)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
