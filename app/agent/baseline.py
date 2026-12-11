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
from app.agent.llm_client import LLMCallError, LLMClient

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

        while True:
            if trace.llm_call_count >= self.max_llm_calls:
                return self._finish(trace, messages, "已达到模型调用上限", FinishReason.MAX_LLM_CALLS_EXCEEDED, started)
            try:
                response = self.llm_client.complete(messages, tools)
            except LLMCallError as exc:
                trace.record_llm_call(exc)
                return self._finish(trace, messages, "模型调用失败，请稍后重试", FinishReason.LLM_ERROR, started)
            trace.record_llm_call(response)

            messages.append(response.assistant_message)
            if not response.tool_calls:
                return self._finish(trace, messages, response.content or "", FinishReason.COMPLETED, started)
            budget_exceeded = False
            for call in response.tool_calls:
                if trace.tool_call_count >= self.max_tool_calls:
                    result = DispatchResult.failure(
                        "TOOL_BUDGET_EXCEEDED", "已达到工具调用上限，跳过本次调用",
                    )
                    dispatched = False
                    budget_exceeded = True
                else:
                    result = self.registry.dispatch(call.name, call.arguments, user_context)
                    dispatched = True
                trace.record_tool_call(call, result, dispatched = dispatched)
                messages.append(self._tool_message(call.id, result))
            if budget_exceeded:
                return self._finish(trace, messages, "已达到工具调用上限", FinishReason.MAX_TOOL_CALLS_EXCEEDED, started)

