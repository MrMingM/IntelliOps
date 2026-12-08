"""原生 Agent 的外围骨架。核心循环由练习者完成。"""

from dataclasses import dataclass
from time import perf_counter
from typing import Any
from uuid import uuid4

from app.agent.llm_client import LLMClient
from app.agent.prompts import SYSTEM_PROMPT
from app.agent.registry import DispatchResult, ToolRegistry
from app.agent.trace import AgentTrace, FinishReason, TraceStore
from app.core.security import UserContext
from app.models.base import utcnow


@dataclass(frozen=True)
class AgentRunResult:
    final_answer: str
    finish_reason: FinishReason
    trace: AgentTrace
    messages: list[dict[str, Any]]


class BaselineAgent:
    def __init__(
        self, llm_client: LLMClient, registry: ToolRegistry, trace_store: TraceStore, *,
        max_llm_calls: int = 8, max_tool_calls: int = 12,
    ) -> None:
        if max_llm_calls < 0 or max_tool_calls < 0:
            raise ValueError("调用次数上限不能为负数")
        self.llm_client = llm_client
        self.registry = registry
        self.trace_store = trace_store
        self.max_llm_calls = max_llm_calls
        self.max_tool_calls = max_tool_calls

    @staticmethod
    def _initial_messages(user_query: str) -> list[dict[str, Any]]:
        return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user_query}]

    def _new_trace(
        self, user_query: str, user_context: UserContext, task_id: str | None,
    ) -> AgentTrace:
        return AgentTrace(
            task_id=str(uuid4()) if task_id is None else task_id,
            user_id=user_context.user_id, user_query=user_query, model_name=self.llm_client.model_name,
        )

    @staticmethod
    def _tool_message(tool_call_id: str, result: DispatchResult) -> dict[str, Any]:
        return {"role": "tool", "tool_call_id": tool_call_id, "content": result.model_dump_json()}

    def _finish(
        self, trace: AgentTrace, messages: list[dict[str, Any]], final_answer: str,
        finish_reason: FinishReason, started: float,
    ) -> AgentRunResult:
        trace.final_answer = final_answer
        trace.finish_reason = finish_reason
        trace.finished_at = utcnow()
        trace.total_latency_ms = (perf_counter() - started) * 1000
        self.trace_store.save(trace)
        return AgentRunResult(final_answer, finish_reason, trace, messages)

    def run(self, user_query: str, user_context: UserContext, task_id: str | None = None) -> AgentRunResult:
        started = perf_counter()
        messages = self._initial_messages(user_query)
        trace = self._new_trace(user_query, user_context, task_id)
        tools = self.registry.get_schemas()

        # TODO (Step 1): 写 while。每轮先检查 trace.llm_call_count，达到上限则用
        # MAX_LLM_CALLS_EXCEEDED 收尾。否则调用 self.llm_client.complete(messages, tools)。
        # TODO (Step 2): 成功时记录 trace.record_llm_call(response)。捕获 LLMCallError 时
        # 记录 trace.record_llm_call(exc)，给用户安全提示并用 LLM_ERROR 收尾。
        # TODO (Step 3): 追加 response.assistant_message。没有工具调用时，用
        # response.content 或空字符串作为最终回答，以 COMPLETED 收尾。
        # TODO (Step 4): 按顺序遍历 response.tool_calls。预算内调用 registry.dispatch，
        # 传入 call.name、call.arguments 和可信 user_context。每次 dispatch 消耗一个名额。
        # TODO (Step 5): 方案一。超预算时构造 TOOL_BUDGET_EXCEEDED 的 DispatchResult，
        # 记录为 dispatched=False。每个调用（含失败和跳过）都记录轨迹并用
        # _tool_message(call.id, result) 追加回复，确保每个编号各有一条回复。
        # TODO (Step 6): 本批只要有超预算调用，全部回传后用 MAX_TOOL_CALLS_EXCEEDED
        # 收尾。刚好用完名额时可继续问模型拿回答。所有退出路径统一走 _finish。
        raise NotImplementedError("请在此实现原生 Agent Loop")
