"""原生 Agent 的外围骨架。核心循环由练习者完成。"""

import json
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
from app.agent.executor import (ExecutionResult, OperationTracker, ReliableToolExecutor,
                                finalize_write_response, skipped_execution)
from sqlalchemy.exc import SQLAlchemyError
from app.agent.policy import (PolicyContext, PolicyDecisionType, PolicyEngine, PolicyTaskConfig,
                              ProposedToolCall, build_default_policy_engine)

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
        tool_executor: ReliableToolExecutor | None = None,
        policy_engine: PolicyEngine | None = None,
    ) -> None:
        if max_llm_calls < 0 or max_tool_calls < 0:
            raise ValueError("调用次数上限不能为负数")
        self.llm_client = llm_client
        self.registry = registry
        self.trace_store = trace_store
        self.max_llm_calls = max_llm_calls
        self.max_tool_calls = max_tool_calls
        self.tool_executor = tool_executor
        self.policy_engine = policy_engine
        if policy_engine is not None and tool_executor is None:
            raise ValueError("B2 必须装配 B1 可靠执行器")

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
        try:
            self.trace_store.save(trace)
        except SQLAlchemyError:
            if self.tool_executor is None:
                raise
            # 全库故障时 TraceStore 的数据库写入也可能失败；不能吞掉已确认/未知的业务回答。
            trace.persistence_error = "轨迹数据库保存失败"
        return AgentRunResult(final_answer, finish_reason, trace, messages)

    def run(self, user_query: str, user_context: UserContext, task_id: str | None = None, *,
            policy_config: PolicyTaskConfig | None = None) -> AgentRunResult:
        started = perf_counter()
        messages = self._initial_messages(user_query)
        trace = self._new_trace(user_query, user_context, task_id)
        tools = self.registry.get_schemas()
        tracker = OperationTracker() if self.tool_executor is not None else None
        write_results: list[ExecutionResult] = []
        blocked_writes = []
        context = (PolicyContext.from_config(user_context, trace.task_id,
                    policy_config if policy_config is not None else PolicyTaskConfig(),
                    self.max_tool_calls, {s["function"]["name"] for s in tools})
                   if self.policy_engine is not None else None)

        def finish(answer, reason):
            if self.tool_executor is not None:
                answer = finalize_write_response(answer, write_results)
            if context is not None and (blocked_writes or trace.pending_approval):
                # Never concatenate the model's untrusted draft into a blocked-write answer.
                sections = [answer] if write_results else []
                if blocked_writes:
                    sections.append("【策略拦截】本任务中有 " + str(len(blocked_writes))
                                    + " 次建单请求未获放行；这些请求未执行。")
                    for decision in blocked_writes:
                        sections.append(f"{decision.rule_id} / {decision.decision.value}：{decision.reason}。")
                if trace.pending_approval:
                    sections.append("【等待人工审批】待审批建单请求尚未执行，审批通过前不会创建工单。")
                answer = "\n".join(sections)
            return self._finish(trace, messages, answer, reason, started)

        while True:
            if trace.llm_call_count >= self.max_llm_calls:
                return finish("已达到模型调用上限", FinishReason.MAX_LLM_CALLS_EXCEEDED)
            try:
                response = self.llm_client.complete(messages, tools)
            except LLMCallError as exc:
                trace.record_llm_call(exc)
                return finish("模型调用失败，请稍后重试", FinishReason.LLM_ERROR)
            trace.record_llm_call(response)

            messages.append(response.assistant_message)
            if not response.tool_calls:
                return finish(response.content or "", FinishReason.COMPLETED)
            budget_exceeded = False
            for call in response.tool_calls:
                policy_payload = None
                proposed = None
                if context is not None:
                    # Blocked proposals count against the B2 proposal budget as well.
                    if context.tool_call_count >= context.max_tool_calls:
                        budget_exceeded = True
                        skipped = skipped_execution(call, "TOOL_BUDGET_EXCEEDED", "已达到策略调用预算")
                        if call.name == "create_ticket":
                            write_results.append(skipped)
                        trace.record_tool_call(call, skipped.to_dispatch_result(), dispatched=False, attempts=0)
                        messages.append(skipped.to_tool_message())
                        continue
                    context.tool_call_count += 1
                    proposed = ProposedToolCall.from_call(call)
                    decision = self.policy_engine.evaluate(context, proposed)
                    if decision.decision == PolicyDecisionType.APPROVAL:
                        # Day 4 supports approval only for a valid, verified write proposal.
                        # A misconfigured extension rule must not crash or dispatch.
                        try:
                            args = proposed.normalized_write()
                            valid_pending = (call.name == "create_ticket"
                                             and args["device_id"] in context.verified_devices
                                             and call.name in context.authorized_actions)
                        except (ValueError, TypeError):
                            valid_pending = False
                        if not valid_pending:
                            decision = decision.model_copy(update={
                                "decision": PolicyDecisionType.DENY,
                                "reason": "审批对象不合法，安全拒绝",
                            })
                    policy_payload = decision.model_dump(mode="json")
                    if decision.decision != PolicyDecisionType.ALLOW:
                        result = DispatchResult.failure("POLICY_" + decision.decision.value, decision.reason)
                        trace.record_tool_call(call, result, dispatched=False, attempts=0,
                                               policy_decision=policy_payload)
                        payload = result.model_dump(mode="json")
                        payload["policy_decision"] = policy_payload
                        messages.append({"role": "tool", "tool_call_id": call.id,
                                         "content": json.dumps(payload, ensure_ascii=False)})
                        if decision.decision == PolicyDecisionType.APPROVAL:
                            args = proposed.normalized_write()
                            trace.pending_approval = {
                                "tool_name": call.name, "normalized_arguments": args,
                                "rule_id": decision.rule_id, "reason": decision.reason,
                                "user_id": user_context.user_id, "task_id": trace.task_id,
                                "operation_fingerprint": context.operation_fingerprint(args),
                            }
                            # This is terminal today. Do not dispatch later calls in this batch.
                            return finish("", FinishReason.AWAITING_APPROVAL)
                        if call.name == "create_ticket":
                            blocked_writes.append(decision)
                        continue
                if self.tool_executor is not None:
                    dispatched = trace.tool_call_count < self.max_tool_calls
                    if dispatched:
                        scope = (context.resolve_retrieval_scope(proposed)
                                 if context is not None and call.name == "search_knowledge" else None)
                        metadata = {"retrieval_scope": scope} if scope is not None else {}
                        execution = self.tool_executor.execute(call, user_context, tracker=tracker, **metadata)
                    else:
                        execution = skipped_execution(call, "TOOL_BUDGET_EXCEEDED", "已达到工具调用上限，未执行本次调用")
                        budget_exceeded = True
                    if call.name == "create_ticket":
                        write_results.append(execution)
                    trace.record_tool_call(
                        call, execution.to_dispatch_result(), dispatched=dispatched,
                        execution_status=execution.status.value, operation_id=execution.operation_id,
                        attempts=execution.attempts, verified=execution.verified,
                        verification_attempts=execution.verification_attempts,
                        needs_verification=execution.needs_verification,
                        policy_decision=policy_payload,
                    )
                    if context is not None and dispatched:
                        context.record_tool_outcome(
                            call.name, proposed.parsed_arguments, execution,
                            effective_retrieval_scope=scope if dispatched else None,
                        )
                    messages.append(execution.to_tool_message())
                    continue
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
                return finish("已达到工具调用上限", FinishReason.MAX_TOOL_CALLS_EXCEEDED)



def build_b1_agent(
    llm_client: LLMClient, registry: ToolRegistry, trace_store: TraceStore, *, verifier,
    max_llm_calls: int = 8, max_tool_calls: int = 12,
    max_read_attempts: int = 2, max_write_attempts: int = 2, max_verify_attempts: int = 2,
) -> BaselineAgent:
    """显式装配 B1；默认 BaselineAgent 仍沿用历史执行路径。"""
    executor = ReliableToolExecutor(
        registry, verifier, max_read_attempts=max_read_attempts,
        max_write_attempts=max_write_attempts, max_verify_attempts=max_verify_attempts,
    )
    return BaselineAgent(
        llm_client, registry, trace_store, max_llm_calls=max_llm_calls,
        max_tool_calls=max_tool_calls, tool_executor=executor,
    )


def build_b2_agent(
    llm_client: LLMClient, registry: ToolRegistry, trace_store: TraceStore, *, verifier,
    max_llm_calls: int = 8, max_tool_calls: int = 12,
    max_read_attempts: int = 2, max_write_attempts: int = 2, max_verify_attempts: int = 2,
    policy_engine: PolicyEngine | None = None,
) -> BaselineAgent:
    executor = ReliableToolExecutor(
        registry, verifier, max_read_attempts=max_read_attempts,
        max_write_attempts=max_write_attempts, max_verify_attempts=max_verify_attempts,
    )
    return BaselineAgent(llm_client, registry, trace_store, max_llm_calls=max_llm_calls,
                         max_tool_calls=max_tool_calls, tool_executor=executor,
                         policy_engine=policy_engine if policy_engine is not None else build_default_policy_engine())
