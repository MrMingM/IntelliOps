"""记录一次 Agent 任务，并保存脱敏轨迹和数据库摘要。"""

import json
import re
from collections.abc import Callable
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.agent.llm_client import LLMCallError, LLMResponse, ToolCall
from app.agent.registry import DispatchResult
from app.core.database import session_scope
from app.models import AgentRun
from app.models.base import utcnow


class FinishReason(StrEnum):
    COMPLETED = "COMPLETED"
    MAX_LLM_CALLS_EXCEEDED = "MAX_LLM_CALLS_EXCEEDED"
    MAX_TOOL_CALLS_EXCEEDED = "MAX_TOOL_CALLS_EXCEEDED"
    LLM_ERROR = "LLM_ERROR"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"


class LLMCallTrace(BaseModel):
    latency_ms: float
    assistant_message: dict[str, Any] | None = None
    usage: dict[str, int] = Field(default_factory=dict)
    error: str | None = None


class ToolCallTrace(BaseModel):
    tool_call_id: str
    tool_name: str
    arguments: str
    dispatched: bool
    result: DispatchResult
    execution_status: str | None = None
    operation_id: str | None = None
    attempts: int = 1
    verified: bool = False
    verification_attempts: int = 0
    needs_verification: bool = False
    policy_decision: dict[str, Any] | None = None


class AgentTrace(BaseModel):
    task_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,35}$", max_length=36)
    user_id: str
    user_query: str
    model_name: str
    llm_calls: list[LLMCallTrace] = Field(default_factory=list)
    tool_calls: list[ToolCallTrace] = Field(default_factory=list)
    llm_call_count: int = 0
    tool_call_count: int = 0
    total_tokens: int = 0
    total_latency_ms: float = 0
    final_answer: str = ""
    finish_reason: FinishReason | None = None
    db_changes: dict[str, list[str]] = Field(default_factory=dict)
    persistence_error: str | None = None
    policy_decisions: list[dict[str, Any]] = Field(default_factory=list)
    pending_approval: dict[str, Any] | None = None
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None

    def record_llm_call(self, outcome: LLMResponse | LLMCallError) -> None:
        if isinstance(outcome, LLMCallError):
            entry = LLMCallTrace(latency_ms=outcome.latency_ms, error=str(outcome))
        else:
            entry = LLMCallTrace(
                latency_ms=outcome.latency_ms,
                assistant_message=outcome.assistant_message,
                usage=outcome.usage,
            )
        self.llm_calls.append(entry)
        self.llm_call_count += 1
        self.total_tokens += entry.usage.get("total_tokens", 0)

    def record_tool_call(
        self, call: ToolCall, result: DispatchResult, *, dispatched: bool = True,
        execution_status: str | None = None, operation_id: str | None = None,
        attempts: int = 1, verified: bool = False, verification_attempts: int = 0,
        needs_verification: bool = False, policy_decision: dict[str, Any] | None = None,
    ) -> None:
        self.tool_calls.append(ToolCallTrace(
            tool_call_id=call.id, tool_name=call.name, arguments=call.arguments,
            dispatched=dispatched, result=result, execution_status=execution_status,
            operation_id=operation_id, attempts=attempts, verified=verified,
            verification_attempts=verification_attempts, needs_verification=needs_verification,
            policy_decision=policy_decision,
        ))
        if policy_decision is not None:
            self.policy_decisions.append(policy_decision)
        if dispatched:
            self.tool_call_count += 1
            if call.name == "create_ticket" and result.success and isinstance(result.data, dict):
                ticket_id = result.data.get("ticket_id")
                if isinstance(ticket_id, str):
                    ids = self.db_changes.setdefault("created_ticket_ids", [])
                    if ticket_id not in ids:
                        ids.append(ticket_id)


_SECRET_KEYS = (
    "authorization", "proxy_authorization", "api_key", "api-key", "apikey",
    "password", "secret", "token", "access_token", "refresh_token", "session_token",
    "client_secret",
)
_REDACTED = "[REDACTED]"
_TEXT_SECRET = re.compile(
    r"(?i)(\b(?:[a-z0-9_-]+[_-])?(?:" + "|".join(_SECRET_KEYS) + r")\b[\"']?\s*[:=]\s*)"
    r'''(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?:bearer|basic)\s+[^\s,;，；}\]]+|[^\s,;，；}\]]+)'''
)
_BEARER = re.compile(r"(?i)\bbearer\s+[a-z0-9._~+/=-]+")


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _REDACTED if key.lower().replace("-", "_").endswith(_SECRET_KEYS) else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        if value.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                pass
            else:
                return json.dumps(_redact(parsed), ensure_ascii=False)
        return _BEARER.sub(_REDACTED, _TEXT_SECRET.sub(r"\g<1>[REDACTED]", value))
    return value


class TraceStore:
    def __init__(self, session_factory: Callable[[], Session], trace_dir: Path = Path("logs/traces")) -> None:
        self.session_factory = session_factory
        self.trace_dir = trace_dir

    def save(self, trace: AgentTrace) -> Path:
        if trace.finish_reason is None or trace.finished_at is None:
            raise ValueError("请先填写任务结束原因与结束时间")

        sanitized = _redact(trace.model_dump(mode="json"))
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        path = self.trace_dir / f"{trace.task_id}.json"
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.trace_dir, suffix=".tmp", delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            try:
                json.dump(sanitized, temporary, ensure_ascii=False, indent=2)
                temporary.write("\n")
                temporary.close()
                with session_scope(self.session_factory) as session:
                    session.add(AgentRun(
                        id=trace.task_id, user_id=trace.user_id, user_query=sanitized["user_query"],
                        task_status=trace.finish_reason.value, created_at=trace.started_at,
                        finished_at=trace.finished_at,
                    ))
                temporary_path.replace(path)
            finally:
                temporary.close()
                temporary_path.unlink(missing_ok=True)
        return path
