import logging
from pathlib import Path
from typing import Any

from lab_core.harness.tools import get_all_tool_definitions
from model_library.agent.config import HistoryCompaction
from model_library.agent.history_compaction import apply_compaction, llm_summary_compactor
from model_library.exceptions import MaxContextWindowExceededError
from model_library.base.input import ToolBody, ToolDefinition


class CompactionController:
    def __init__(self, adapter):
        self.adapter = adapter
        self.config: HistoryCompaction | None = None
        self.state = {}
        self.summaries = []

    def configure(self, config: HistoryCompaction | None, output_dir: Path | None):
        if config is not None and output_dir is None:
            raise ValueError("An explicit project output directory is required for compaction")
        self.config = config
        self.output_dir = output_dir
        self.hook = llm_summary_compactor(self.adapter._llm, config) if config is not None else None
        if config is not None and self.hook is None:
            raise ValueError("Compaction requires real registry/context-window metadata; refusing silent disablement")

    def tool_definitions(self):
        definitions = []
        for tool in get_all_tool_definitions():
            params = tool["parameters"]
            definitions.append(ToolDefinition(name=tool["name"], body=ToolBody(name=tool["name"], description=tool["description"], properties=params["properties"], required=params["required"])))
        return definitions

    async def apply(self, trigger: str):
        if self.hook is None or not self.adapter._completed_turns:
            return False
        history, summary = await apply_compaction(
            self.hook,
            self.adapter._history,
            trigger=trigger,
            state=self.state,
            compactions=self.summaries,
            turn_number=len(self.adapter._completed_turns),
            tools=self.tool_definitions(),
            previous_turn=self.adapter._completed_turns[-1],
            output_dir=self.output_dir,
            question_id=self.adapter.model,
            run_id=None,
            logger=logging.getLogger("hlab.compaction"),
        )
        self.adapter._record("compaction", {"trigger": trigger, "success": summary.success if summary else None, "before": len(self.adapter._history), "after": len(history)})
        if summary is not None and summary.success:
            self.adapter._history = history
            return True
        return False

    async def before_query(self):
        return await self.apply("each_turn")

    async def on_context_overflow(self):
        if self.config is None or not self.config.compact_on_max_context:
            raise MaxContextWindowExceededError()
        compacted = await self.apply("max_context")
        if not compacted:
            raise MaxContextWindowExceededError()
        return True
