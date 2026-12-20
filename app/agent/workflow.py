"""M1: controlled LangGraph orchestration over the frozen B1/B2 components.

The graph is compiled for each run. Only JSON-native patches cross its edges;
the trusted policy context, tracker and trace belong to that run's callbacks.
No checkpoint or approval resumption is implemented in Day 5.
"""

import hashlib
import json
from copy import deepcopy
from dataclasses import asdict
from time import perf_counter
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from app.agent.baseline import AgentRunResult, BaselineAgent
from app.agent.executor import (
    ExecutionResult, ExecutionStatus, OperationTracker, ReliableToolExecutor,
    finalize_write_response, skipped_execution,
)
from app.agent.llm_client import LLMCallError, LLMClient, ToolCall
from app.agent.policy import (
    PolicyContext, PolicyDecisionType, PolicyEngine, PolicyTaskConfig,
    ProposedToolCall, build_default_policy_engine,
)
from app.agent.registry import DispatchResult, ToolRegistry
from app.agent.trace import FinishReason, TraceStore
from app.core.security import UserContext


class WorkflowState(TypedDict):
    # Trusted snapshots; never populated from the model's text or arguments.
    task_id: str
    user_query: str
    user_snapshot: dict[str, Any]
    policy_config_snapshot: dict[str, Any]
    verified_devices: dict[str, dict[str, Any]]
    collected_evidence: list[dict[str, Any]]
    denied_devices: list[str]
    operation_records: dict[str, dict[str, Any]]
    write_results: list[dict[str, Any]]
    has_unresolved_write: bool
    # Untrusted model proposals and conversation.
    messages: list[dict[str, Any]]
    pending_tool_calls: list[dict[str, Any]]
    current_tool_call: dict[str, Any] | None
    draft_answer: str
    # Control and observation data.
    current_decision: dict[str, Any] | None
    llm_call_count: int
    tool_proposal_count: int
    repeated_block_counts: dict[str, int]
    denied_write_count: int
    batch_budget_exceeded: bool
    blocked_writes: list[dict[str, Any]]
    pending_approval: dict[str, Any] | None
    finish_reason: str | None
    final_answer: str
    error_message: str | None
    trace_summary: dict[str, Any]


def _current_call(state: WorkflowState) -> ToolCall:
    raw = state["current_tool_call"]
    if raw is None:
        raise RuntimeError("当前节点缺少待处理工具")
    return ToolCall(**raw)


def _block_fingerprint(proposed: ProposedToolCall, decision: dict[str, Any]) -> str:
    arguments: Any = proposed.parsed_arguments
    if proposed.tool_name == "create_ticket":
        try:
            arguments = proposed.normalized_write()
        except (TypeError, ValueError):
            pass
    if arguments is None:
        arguments = proposed.raw_arguments
    payload = [proposed.tool_name, arguments, decision["decision"], decision["rule_id"]]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True,
                                    separators=(",", ":")).encode()).hexdigest()


def _route_decide(state: WorkflowState) -> str:
    return "finalize" if state["finish_reason"] is not None else "policy_check"


def _route_policy(state: WorkflowState) -> str:
    decision = state["current_decision"]
    if decision is None:
        raise RuntimeError("策略门禁缺少决策")
    if decision["decision"] == PolicyDecisionType.ALLOW:
        return "execute_tool"
    if decision["decision"] == PolicyDecisionType.APPROVAL:
        return "request_approval"
    return "handle_policy_block"


def _route_processed(state: WorkflowState) -> str:
    if state["finish_reason"] is not None or state["has_unresolved_write"]:
        return "finalize"
    if state["pending_tool_calls"]:
        return "policy_check"
    return "agent_decide"


class LangGraphAgent(BaselineAgent):
    """Reuse BaselineAgent's message/trace helpers, never its run loop."""

    def __init__(
        self, llm_client: LLMClient, registry: ToolRegistry, trace_store: TraceStore, *,
        tool_executor: ReliableToolExecutor | None = None,
        policy_engine: PolicyEngine | None = None,
        max_llm_calls: int = 8, max_tool_calls: int = 12,
        max_repeated_blocks: int = 3,
        max_denied_writes: int = 3,
    ) -> None:
        if tool_executor is None or policy_engine is None:
            raise ValueError("M1 必须装配 B1 可靠执行器与 B2 策略引擎")
        if type(max_repeated_blocks) is not int or max_repeated_blocks < 1:
            raise ValueError("重复拦截上限必须为正整数")
        if type(max_denied_writes) is not int or max_denied_writes < 1:
            raise ValueError("拒绝写操作上限必须为正整数")
        super().__init__(llm_client, registry, trace_store,
                         max_llm_calls=max_llm_calls, max_tool_calls=max_tool_calls,
                         tool_executor=tool_executor, policy_engine=policy_engine)
        self.max_repeated_blocks = max_repeated_blocks
        self.max_denied_writes = max_denied_writes
        self.last_state: dict[str, Any] | None = None
        # A snapshot of the actual compiled graph's edges, not a graph retaining callbacks.
        self.last_graph_edges: list[tuple[str, str, bool]] = []

    def run(
        self, user_query: str, user_context: UserContext, task_id: str | None = None, *,
        policy_config: PolicyTaskConfig | None = None,
    ) -> AgentRunResult:
        started = perf_counter()
        self.last_state = None
        self.last_graph_edges = []
        trace = self._new_trace(user_query, user_context, task_id)
        schemas = self.registry.get_schemas()
        config = policy_config if policy_config is not None else PolicyTaskConfig()
        context = PolicyContext.from_config(
            user_context, trace.task_id, config, self.max_tool_calls,
            {schema["function"]["name"] for schema in schemas},
        )
        tracker = OperationTracker()
        write_results: list[ExecutionResult] = []

        def trusted_snapshot() -> dict[str, Any]:
            return {
                "verified_devices": {
                    key: value.model_dump(mode="json") for key, value in context.verified_devices.items()
                },
                "collected_evidence": [value.model_dump(mode="json") for value in context.collected_evidence],
                "denied_devices": sorted(context.denied_devices),
                "operation_records": {
                    op.operation_id: {
                        "tool_name": op.tool_name, "request_fingerprint": fingerprint,
                        "tool_call_id": op.tool_call_id, "raw_arguments": op.raw_arguments,
                        "result": tracker.results[op.operation_id].model_dump(mode="json")
                        if op.operation_id in tracker.results else None,
                    }
                    for (_, fingerprint), op in tracker.contexts.items()
                },
                "has_unresolved_write": tracker.has_unresolved_write,
                "write_results": [result.model_dump(mode="json") for result in write_results],
            }

        def agent_decide(state: WorkflowState) -> dict[str, Any]:
            if state["llm_call_count"] >= self.max_llm_calls:
                return {
                    "finish_reason": FinishReason.MAX_LLM_CALLS_EXCEEDED.value,
                    "draft_answer": "已达到模型调用上限", "pending_tool_calls": [],
                }
            try:
                response = self.llm_client.complete(deepcopy(state["messages"]), deepcopy(schemas))
            except Exception as exc:
                # The client contract uses LLMCallError. A custom client may
                # raise another exception; fail closed without leaking its text.
                error = exc if isinstance(exc, LLMCallError) else LLMCallError("模型调用失败")
                trace.record_llm_call(error)
                return {
                    "llm_call_count": trace.llm_call_count,
                    "error_message": "模型调用失败，请稍后重试",
                    "draft_answer": "模型调用失败，请稍后重试",
                    "finish_reason": FinishReason.LLM_ERROR.value,
                    "pending_tool_calls": [],
                }
            trace.record_llm_call(response)
            patch = {
                "llm_call_count": trace.llm_call_count,
                "messages": [*state["messages"], deepcopy(response.assistant_message)],
                "pending_tool_calls": [asdict(call) for call in response.tool_calls],
                "batch_budget_exceeded": False,
            }
            if not response.tool_calls:
                patch.update(draft_answer=response.content or "",
                             finish_reason=FinishReason.COMPLETED.value)
            return patch

        def policy_check(state: WorkflowState) -> dict[str, Any]:
            raw, *remaining = state["pending_tool_calls"]
            call = ToolCall(**raw)
            patch = {"current_tool_call": raw, "pending_tool_calls": remaining}
            if context.tool_call_count >= context.max_tool_calls:
                patch.update(
                    current_decision={"decision": "BUDGET_EXCEEDED", "rule_id": "BUDGET",
                                      "reason": "已达到策略调用预算"},
                    batch_budget_exceeded=True,
                )
                return patch
            context.tool_call_count += 1
            proposed = ProposedToolCall.from_call(call)
            decision = self.policy_engine.evaluate(context, proposed)
            if decision.decision == PolicyDecisionType.APPROVAL:
                # Match the B2 validation, including custom policy extension rules.
                try:
                    args = proposed.normalized_write()
                    valid = (call.name == "create_ticket"
                             and args["device_id"] in context.verified_devices
                             and call.name in context.authorized_actions)
                except (ValueError, TypeError):
                    valid = False
                if not valid:
                    decision = decision.model_copy(update={
                        "decision": PolicyDecisionType.DENY,
                        "reason": "审批对象不合法，安全拒绝",
                    })
            patch.update(current_decision=decision.model_dump(mode="json"),
                         tool_proposal_count=context.tool_call_count)
            return patch

        def execute_tool(state: WorkflowState) -> dict[str, Any]:
            decision = state["current_decision"]
            if (decision is None or decision["decision"] != PolicyDecisionType.ALLOW
                    or state["has_unresolved_write"] or tracker.has_unresolved_write):
                raise RuntimeError("没有有效的策略放行，禁止执行工具")
            call = _current_call(state)
            proposed = ProposedToolCall.from_call(call)
            scope = context.resolve_retrieval_scope(proposed) if call.name == "search_knowledge" else None
            metadata = {"retrieval_scope": scope} if scope is not None else {}
            execution = self.tool_executor.execute(call, user_context, tracker=tracker, **metadata)
            if call.name == "create_ticket":
                write_results.append(execution)
            trace.record_tool_call(
                call, execution.to_dispatch_result(), dispatched=True,
                execution_status=execution.status.value, operation_id=execution.operation_id,
                attempts=execution.attempts, verified=execution.verified,
                verification_attempts=execution.verification_attempts,
                needs_verification=execution.needs_verification, policy_decision=decision,
            )
            context.record_tool_outcome(call.name, proposed.parsed_arguments, execution,
                                        effective_retrieval_scope=scope)
            patch = {
                **trusted_snapshot(),
                "messages": [*state["messages"], execution.to_tool_message()],
                "current_tool_call": None, "current_decision": None,
            }
            if execution.status == ExecutionStatus.OUTCOME_UNKNOWN or tracker.has_unresolved_write:
                patch.update(has_unresolved_write=True, pending_tool_calls=[],
                             finish_reason=FinishReason.COMPLETED.value,
                             draft_answer="提交结果尚未确认，请勿盲目重复提交。")
            return patch

        def policy_feedback(call: ToolCall, decision: dict[str, Any]) -> dict[str, Any]:
            result = DispatchResult.failure("POLICY_" + decision["decision"], decision["reason"])
            trace.record_tool_call(call, result, dispatched=False, attempts=0, policy_decision=decision)
            payload = result.model_dump(mode="json")
            payload["policy_decision"] = decision
            return {"role": "tool", "tool_call_id": call.id,
                    "content": json.dumps(payload, ensure_ascii=False)}

        def handle_policy_block(state: WorkflowState) -> dict[str, Any]:
            call = _current_call(state)
            decision = state["current_decision"]
            if decision is None:
                raise RuntimeError("策略拦截缺少决策")
            messages = list(state["messages"])
            blocked = list(state["blocked_writes"])
            repeated = dict(state["repeated_block_counts"])
            denied_writes = state["denied_write_count"]
            patch = {"current_tool_call": None, "current_decision": None}
            if decision["decision"] == "BUDGET_EXCEEDED":
                # Terminal batch: drain only synthetic skipped responses in this node.
                # An arbitrarily large LLM batch must not consume graph recursion steps.
                for skipped_call in [call, *map(lambda raw: ToolCall(**raw), state["pending_tool_calls"])]:
                    skipped = skipped_execution(skipped_call, "TOOL_BUDGET_EXCEEDED", "已达到策略调用预算")
                    if skipped_call.name == "create_ticket":
                        write_results.append(skipped)
                        blocked.append({**decision, "tool_call_id": skipped_call.id})
                    trace.record_tool_call(skipped_call, skipped.to_dispatch_result(),
                                           dispatched=False, attempts=0)
                    messages.append(skipped.to_tool_message())
                patch.update(pending_tool_calls=[], batch_budget_exceeded=True,
                             finish_reason=FinishReason.MAX_TOOL_CALLS_EXCEEDED.value,
                             draft_answer="已达到工具调用上限")
            else:
                messages.append(policy_feedback(call, decision))
                if call.name == "create_ticket":
                    blocked.append({**decision, "tool_call_id": call.id})
                key = _block_fingerprint(ProposedToolCall.from_call(call), decision)
                repeated[key] = repeated.get(key, 0) + 1
                if repeated[key] >= self.max_repeated_blocks:
                    patch.update(pending_tool_calls=[],
                                 finish_reason=FinishReason.MAX_TOOL_CALLS_EXCEEDED.value,
                                 draft_answer="已达到重复策略拦截上限")
                if decision["decision"] == PolicyDecisionType.DENY and call.name == "create_ticket":
                    denied_writes += 1
                    if denied_writes >= self.max_denied_writes:
                        patch.update(pending_tool_calls=[],
                                     finish_reason=FinishReason.MAX_TOOL_CALLS_EXCEEDED.value,
                                     draft_answer="已达到拒绝写操作上限")
            return {**patch, "messages": messages, "blocked_writes": blocked,
                    "write_results": [result.model_dump(mode="json") for result in write_results],
                    "repeated_block_counts": repeated, "denied_write_count": denied_writes}

        def request_approval(state: WorkflowState) -> dict[str, Any]:
            call = _current_call(state)
            decision = state["current_decision"]
            if decision is None or decision["decision"] != PolicyDecisionType.APPROVAL:
                raise RuntimeError("缺少有效待审批决策")
            message = policy_feedback(call, decision)
            args = ProposedToolCall.from_call(call).normalized_write()
            pending = {
                "tool_name": call.name, "normalized_arguments": args,
                "rule_id": decision["rule_id"], "reason": decision["reason"],
                "user_id": user_context.user_id, "task_id": trace.task_id,
                "operation_fingerprint": context.operation_fingerprint(args),
            }
            trace.pending_approval = pending
            return {
                "messages": [*state["messages"], message], "pending_approval": pending,
                "pending_tool_calls": [], "current_tool_call": None, "current_decision": None,
                "finish_reason": FinishReason.AWAITING_APPROVAL.value, "draft_answer": "",
            }

        def finalize(state: WorkflowState) -> dict[str, Any]:
            answer = finalize_write_response(state["draft_answer"], write_results)
            # Budget-skipped writes are already represented by B1 skipped_execution.
            blocked = [d for d in state["blocked_writes"] if d["decision"] != "BUDGET_EXCEEDED"]
            if blocked or trace.pending_approval:
                sections = [answer] if write_results else []
                if blocked:
                    sections.append("【策略拦截】本任务中有 " + str(len(blocked))
                                    + " 次建单请求未获放行；这些请求未执行。")
                    sections.extend(f'{d["rule_id"]} / {d["decision"]}：{d["reason"]}。' for d in blocked)
                if trace.pending_approval:
                    sections.append("【等待人工审批】待审批建单请求尚未执行，审批通过前不会创建工单。")
                answer = "\n".join(sections)
            reason = FinishReason(state["finish_reason"] or FinishReason.COMPLETED.value)
            # Reuse B2's trace persistence and database-outage handling.
            result = self._finish(trace, state["messages"], answer, reason, started)
            return {"final_answer": result.final_answer, "finish_reason": reason.value,
                    "trace_summary": trace.model_dump(mode="json")}

        builder = StateGraph(WorkflowState)
        for name, node in (
            ("agent_decide", agent_decide), ("policy_check", policy_check),
            ("execute_tool", execute_tool), ("handle_policy_block", handle_policy_block),
            ("request_approval", request_approval), ("finalize", finalize),
        ):
            builder.add_node(name, node)
        builder.add_edge(START, "agent_decide")
        builder.add_conditional_edges("agent_decide", _route_decide,
                                      {"finalize": "finalize", "policy_check": "policy_check"})
        builder.add_conditional_edges("policy_check", _route_policy, {
            "execute_tool": "execute_tool", "request_approval": "request_approval",
            "handle_policy_block": "handle_policy_block",
        })
        for node in ("execute_tool", "handle_policy_block"):
            builder.add_conditional_edges(node, _route_processed, {
                "finalize": "finalize", "policy_check": "policy_check", "agent_decide": "agent_decide",
            })
        builder.add_edge("request_approval", "finalize")
        builder.add_edge("finalize", END)
        graph = builder.compile()
        self.last_graph_edges = [
            (edge.source, edge.target, edge.conditional) for edge in graph.get_graph().edges
        ]
        initial: WorkflowState = {
            "task_id": trace.task_id, "user_query": user_query, "user_snapshot": asdict(user_context),
            "policy_config_snapshot": {**config.model_dump(mode="json"),
                                       "effective_authorized_actions": sorted(context.authorized_actions)},
            **trusted_snapshot(),
            "messages": self._initial_messages(user_query), "pending_tool_calls": [],
            "current_tool_call": None, "draft_answer": "", "current_decision": None,
            "llm_call_count": 0, "tool_proposal_count": 0, "repeated_block_counts": {},
            "denied_write_count": 0,
            "batch_budget_exceeded": False, "blocked_writes": [], "pending_approval": None,
            "finish_reason": None, "final_answer": "", "error_message": None, "trace_summary": {},
        }
        recursion_limit = max(50, self.max_llm_calls * 3 + self.max_tool_calls * 4 + 16)
        final = graph.invoke(initial, config={"recursion_limit": recursion_limit})
        self.last_state = deepcopy(final)
        return AgentRunResult(final["final_answer"], FinishReason(final["finish_reason"]), trace, final["messages"])


def build_m1_agent(
    llm_client: LLMClient, registry: ToolRegistry, trace_store: TraceStore, *, verifier,
    max_llm_calls: int = 8, max_tool_calls: int = 12,
    max_read_attempts: int = 2, max_write_attempts: int = 2, max_verify_attempts: int = 2,
    max_repeated_blocks: int = 3, max_denied_writes: int = 3,
    policy_engine: PolicyEngine | None = None,
) -> LangGraphAgent:
    executor = ReliableToolExecutor(
        registry, verifier, max_read_attempts=max_read_attempts, max_write_attempts=max_write_attempts,
        max_verify_attempts=max_verify_attempts,
    )
    return LangGraphAgent(
        llm_client, registry, trace_store, tool_executor=executor,
        policy_engine=policy_engine if policy_engine is not None else build_default_policy_engine(),
        max_llm_calls=max_llm_calls, max_tool_calls=max_tool_calls,
        max_repeated_blocks=max_repeated_blocks, max_denied_writes=max_denied_writes,
    )
