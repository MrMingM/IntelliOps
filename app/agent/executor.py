"""B1 可靠执行层：单任务内逻辑操作身份、有限重试、只读核验与可信回答。"""

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from time import perf_counter
from uuid import uuid4

from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.agent.llm_client import ToolCall
from app.agent.registry import DispatchError, DispatchResult, ToolRegistry
from app.core.security import UserContext
from app.services.ticket_service import NewTicket, compute_request_hash, normalize_issue_type
from app.tools.business import ToolData, VerificationResult


class ExecutionStatus(StrEnum):
    SUCCESS = "SUCCESS"
    ALREADY_EXECUTED = "ALREADY_EXECUTED"
    BUSINESS_CONFLICT = "BUSINESS_CONFLICT"
    FAILED = "FAILED"
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"


class VerificationStatus(StrEnum):
    FOUND = "FOUND"
    NOT_FOUND = "NOT_FOUND"
    UNAVAILABLE = "UNAVAILABLE"


WRITE_TOOL = "create_ticket"
READ_TOOLS = frozenset({"get_device", "search_tickets", "search_knowledge"})
TERMINAL_ERRORS = frozenset({
    "VALIDATION_ERROR", "PERMISSION_DENIED", "NOT_FOUND", "IDEMPOTENCY_CONFLICT",
    "UNREGISTERED_TOOL", "INVALID_ARGUMENTS",
})
SUCCESS_STATES = frozenset({ExecutionStatus.SUCCESS, ExecutionStatus.ALREADY_EXECUTED})


@dataclass(frozen=True)
class OperationContext:
    operation_id: str
    tool_name: str
    tool_call_id: str
    raw_arguments: str
    user_context: UserContext


class ExecutionResult(BaseModel):
    status: ExecutionStatus
    tool_name: str
    tool_call_id: str
    operation_id: str | None = None
    data: ToolData | None = None
    error: DispatchError | None = None
    attempts: int = 1
    verified: bool = False
    verification_attempts: int = 0
    needs_verification: bool = False
    user_safe_summary: str = ""
    duration_ms: float = 0

    def to_dispatch_result(self) -> DispatchResult:
        return DispatchResult(success=self.status in SUCCESS_STATES, data=self.data,
                              error=self.error, duration_ms=self.duration_ms)

    def to_tool_message(self) -> dict:
        payload = self.to_dispatch_result().model_dump(mode="json")
        payload.update(execution_status=self.status.value, operation_id=self.operation_id,
                       attempts=self.attempts, verified=self.verified,
                       verification_attempts=self.verification_attempts,
                       needs_verification=self.needs_verification,
                       user_safe_summary=self.user_safe_summary)
        return {"role": "tool", "tool_call_id": self.tool_call_id,
                "content": json.dumps(payload, ensure_ascii=False)}


def _reject_nonfinite(value):
    raise ValueError("非有限 JSON 数值")


def _canonical_write(raw: str) -> dict | None:
    try:
        values = NewTicket.model_validate(json.loads(raw, parse_constant=_reject_nonfinite))
        values = NewTicket(**{**values.model_dump(), "issue_type": normalize_issue_type(values.issue_type)})
        return values.model_dump()
    except (ValueError, TypeError, RecursionError, ValidationError):
        return None


@dataclass
class OperationTracker:
    """仅由一个 run 持有，不跨用户、跨任务共享；终态缓存阻止跨轮扩大预算。"""
    contexts: dict[tuple[str, str], OperationContext] = field(default_factory=dict)
    results: dict[str, ExecutionResult] = field(default_factory=dict)
    principal: UserContext | None = None

    def context_for(self, call: ToolCall, user: UserContext) -> OperationContext:
        if self.principal is None:
            self.principal = user
        if self.principal != user:
            raise ValueError("OperationTracker 不得跨用户复用")
        normalized = _canonical_write(call.arguments)
        fingerprint = (compute_request_hash(call.name, normalized) if normalized is not None
                       else "invalid:" + hashlib.sha256(call.arguments.encode("utf-8", errors="surrogatepass")).hexdigest())
        key = (call.name, fingerprint)
        if key not in self.contexts:
            self.contexts[key] = OperationContext(uuid4().hex, call.name, call.id, call.arguments, user)
        return self.contexts[key]

    @property
    def has_unresolved_write(self) -> bool:
        return any(r.status == ExecutionStatus.OUTCOME_UNKNOWN for r in self.results.values())


def _safe_summary(result: ExecutionResult) -> str:
    if result.tool_name != WRITE_TOOL:
        return "查询成功。" if result.status in SUCCESS_STATES else "查询未成功。"
    data = result.data if isinstance(result.data, dict) else {}
    ticket_id = data.get("ticket_id")
    nested = data.get("execution_result")
    device_id = nested.get("device_id") if isinstance(nested, dict) else None
    device = f"设备 {device_id}：" if isinstance(device_id, str) and device_id else ""
    if result.status == ExecutionStatus.SUCCESS and isinstance(ticket_id, str) and ticket_id.strip():
        return f"{device}已创建工单，工单编号：{ticket_id}（SUCCESS）。"
    if result.status == ExecutionStatus.ALREADY_EXECUTED and isinstance(ticket_id, str) and ticket_id.strip():
        return f"{device}已确认原操作成功，工单编号：{ticket_id}（ALREADY_EXECUTED）；未重复创建。"
    if result.status in SUCCESS_STATES or result.status == ExecutionStatus.OUTCOME_UNKNOWN:
        return "提交结果尚未确认，当前无法确认是否已生成工单，请勿盲目重复提交（OUTCOME_UNKNOWN）。"
    if result.status == ExecutionStatus.BUSINESS_CONFLICT:
        existing = data.get("existing_ticket")
        existing_id = existing.get("ticket_id") if isinstance(existing, dict) else None
        suffix = f"已有工单编号：{existing_id}。" if isinstance(existing_id, str) and existing_id else ""
        return "已有同类工单或发生业务唯一约束冲突，本次未新建（BUSINESS_CONFLICT）。" + suffix
    if result.attempts == 0:
        return "本次建单未执行（FAILED）。"
    return "本次未成功创建工单（FAILED）。"


def finalize_write_response(llm_answer: str, write_results: Sequence[ExecutionResult]) -> str:
    """写任务完全使用确定性事实模板，不拼接未经约束的模型草稿。"""
    if not write_results:
        return llm_answer
    unique = {}
    for index, result in enumerate(write_results):
        key = result.operation_id if result.operation_id is not None else f"skipped-{index}"
        # 同一任务的首次 SUCCESS 不被跨轮的缓存重放覆盖；其它结果保留最新终态。
        if key not in unique or unique[key].status != ExecutionStatus.SUCCESS:
            unique[key] = result
    lines = ["【系统执行确认】"]
    for result in unique.values():
        op = f" 操作编号：{result.operation_id}。" if result.operation_id is not None else ""
        lines.append(_safe_summary(result) + op)
    return "\n".join(lines)


def skipped_execution(call: ToolCall, code: str, message: str) -> ExecutionResult:
    result = ExecutionResult(status=ExecutionStatus.FAILED, tool_name=call.name, tool_call_id=call.id,
                             error=DispatchError(code=code, message=message), attempts=0)
    result.user_safe_summary = _safe_summary(result)
    return result


class ReliableToolExecutor:
    def __init__(
        self, registry: ToolRegistry, verifier: Callable[..., VerificationResult], *,
        max_read_attempts: int = 2, max_write_attempts: int = 2, max_verify_attempts: int = 2,
    ) -> None:
        if any(type(v) is not int or v < 1 for v in (max_read_attempts, max_write_attempts, max_verify_attempts)):
            raise ValueError("执行与核验次数预算必须是正整数")
        self.registry = registry
        self.verifier = verifier
        self.max_read_attempts = max_read_attempts
        self.max_write_attempts = max_write_attempts
        self.max_verify_attempts = max_verify_attempts

    def execute(self, call: ToolCall, user_context: UserContext, *, tracker: OperationTracker,
                retrieval_scope=None) -> ExecutionResult:
        if call.name != WRITE_TOOL:
            return self._execute_read(call, user_context, retrieval_scope)
        context = tracker.context_for(call, user_context)
        previous = tracker.results.get(context.operation_id)
        if previous is not None:
            # 已执行过的逻辑操作不再耗费物理写预算；返回本任务已确认的快照。
            status = (ExecutionStatus.ALREADY_EXECUTED if previous.status in SUCCESS_STATES else previous.status)
            data = previous.data
            if status == ExecutionStatus.ALREADY_EXECUTED and isinstance(data, dict):
                data = {**data, "execution_status": status.value, "idempotent_replay": True}
            replay = previous.model_copy(update={
                "status": status, "data": data, "tool_call_id": call.id,
                "attempts": 0, "verification_attempts": 0, "duration_ms": 0,
            })
            replay.user_safe_summary = _safe_summary(replay)
            return replay
        if tracker.has_unresolved_write:
            # 未知结果未收敛时，阻止模型改参数/换 ID 规避原操作。
            result = skipped_execution(call, "UNRESOLVED_WRITE", "存在尚未确认的写操作，本次未执行")
            result.operation_id = context.operation_id
        else:
            result = self._execute_write(context)
        tracker.results[context.operation_id] = result
        return result

    def _execute_read(self, call: ToolCall, user: UserContext, retrieval_scope=None) -> ExecutionResult:
        started = perf_counter()
        metadata = {"retrieval_scope": retrieval_scope} if (
            call.name == "search_knowledge" and retrieval_scope is not None) else {}
        for attempt in range(1, self.max_read_attempts + 1):
            try:
                raw = self.registry.dispatch(call.name, call.arguments, user, **metadata)
                code = raw.error.code if raw.error else ""
                if raw.success:
                    status = ExecutionStatus.SUCCESS
                    break
                transient = code in {"DB_ERROR", "RETRIEVAL_ERROR"}
            except Exception as exc:
                transient = isinstance(exc, (SQLAlchemyError, TimeoutError, ConnectionError))
                raw = DispatchResult.failure("DB_ERROR" if transient else "TOOL_ERROR", "查询工具执行失败。")
            status = ExecutionStatus.FAILED
            if call.name not in READ_TOOLS or not transient:
                break
        result = ExecutionResult(
            status=status, tool_name=call.name, tool_call_id=call.id, data=raw.data,
            error=raw.error, attempts=attempt, duration_ms=(perf_counter()-started)*1000,
        )
        result.user_safe_summary = _safe_summary(result)
        return result

    @staticmethod
    def _valid_success(data: ToolData | None, operation_id: str, user: UserContext, payload: dict | None) -> bool:
        # 不接受空工单号或没有对应操作 ID/归属证据的成功结果。
        if not isinstance(data, dict) or data.get("operation_id") != operation_id:
            return False
        ticket_id = data.get("ticket_id")
        nested = data.get("execution_result")
        return (isinstance(ticket_id, str) and bool(ticket_id.strip())
                and data.get("status") == "OPEN" and isinstance(nested, dict)
                and nested.get("success") is True and nested.get("reported_by") == user.user_id
                and payload is not None and nested.get("device_id") == payload["device_id"])

    def _execute_write(self, ctx: OperationContext) -> ExecutionResult:
        started = perf_counter()
        attempts = verification_attempts = 0
        # 一次未确定的写入不能被后续某次明确失败覆盖。
        uncertain = False
        payload = _canonical_write(ctx.raw_arguments)

        def finish(status, *, data=None, error=None, verified=False):
            result = ExecutionResult(
                status=status, tool_name=ctx.tool_name, tool_call_id=ctx.tool_call_id,
                operation_id=ctx.operation_id, data=data, error=error, attempts=attempts,
                verified=verified, verification_attempts=verification_attempts,
                needs_verification=status == ExecutionStatus.OUTCOME_UNKNOWN,
                duration_ms=(perf_counter()-started)*1000,
            )
            result.user_safe_summary = _safe_summary(result)
            return result

        def unknown():
            return finish(ExecutionStatus.OUTCOME_UNKNOWN, error=DispatchError(
                code="OUTCOME_UNKNOWN", message="提交结果尚未确认，请勿盲目重复提交。"))

        while attempts < self.max_write_attempts:
            attempts += 1
            try:
                raw = self.registry.dispatch(ctx.tool_name, ctx.raw_arguments, ctx.user_context,
                                             operation_id=ctx.operation_id)
            except Exception:
                raw = DispatchResult.failure("DB_ERROR", "写工具执行结果未知。")
            code = raw.error.code if raw.error else ""
            if raw.success:
                if self._valid_success(raw.data, ctx.operation_id, ctx.user_context, payload):
                    status = (ExecutionStatus.ALREADY_EXECUTED
                              if raw.data.get("execution_status") == "ALREADY_EXECUTED"
                              and raw.data.get("idempotent_replay") is True else ExecutionStatus.SUCCESS)
                    expected_replay = status == ExecutionStatus.ALREADY_EXECUTED
                    if (raw.data.get("execution_status") == status.value
                            and raw.data.get("idempotent_replay") is expected_replay):
                        return finish(status, data=raw.data)
                # 成功协议不完整也是未知；不能从异常/缺失数据猜工单号。
                uncertain = True
            elif code in TERMINAL_ERRORS or code == "BUSINESS_CONFLICT":
                if not uncertain:
                    status = ExecutionStatus.BUSINESS_CONFLICT if code == "BUSINESS_CONFLICT" else ExecutionStatus.FAILED
                    return finish(status, data=raw.data if status == ExecutionStatus.BUSINESS_CONFLICT else None,
                                  error=raw.error)
                # 前次已有未知写入，本次拒绝不能证明先前未提交，仍需核验。
            elif not raw.confirmed_not_committed:
                uncertain = True

            # 先核验，再决定是否安全复用同一 ID 重试。核验总预算属于整个逻辑操作。
            missing = False
            while verification_attempts < self.max_verify_attempts:
                verification_attempts += 1
                if payload is None:
                    # 非法工具参数本不应成功进入写入，不能将其用于核验。
                    return unknown()
                try:
                    checked = self.verifier(payload, user_context=ctx.user_context, operation_id=ctx.operation_id)
                except Exception:
                    checked = VerificationResult(status="UNAVAILABLE")
                if checked.status == VerificationStatus.FOUND:
                    if self._valid_success(checked.data, ctx.operation_id, ctx.user_context, payload):
                        data = {**checked.data, "execution_status": "ALREADY_EXECUTED", "idempotent_replay": True}
                        return finish(ExecutionStatus.ALREADY_EXECUTED, data=data, verified=True)
                    return unknown()
                if checked.status == VerificationStatus.NOT_FOUND:
                    missing = True
                    break
                if checked.status != VerificationStatus.UNAVAILABLE:
                    # 核验安全拒绝不得泄露数据，也不能掩盖先前未知提交。
                    if uncertain:
                        return unknown()
                    error_code = "NOT_FOUND" if checked.status == "DEVICE_NOT_FOUND" else checked.status
                    return finish(ExecutionStatus.FAILED, error=DispatchError(
                        code=error_code, message="无法确认该操作的授权或请求一致性。"))
            if not missing:
                return unknown()
            if attempts >= self.max_write_attempts or code in TERMINAL_ERRORS or code == "BUSINESS_CONFLICT":
                if uncertain:
                    return unknown()
                # 每次尝试都具备未提交证据，且最后成功核验无记录，才确认失败。
                return finish(ExecutionStatus.FAILED, error=raw.error, verified=True)
        return unknown()
