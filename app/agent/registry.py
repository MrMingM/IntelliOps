"""登记允许调用的工具，并将模型参数和可信身份分开传递。"""

import json
from copy import deepcopy
from time import perf_counter
from typing import Any, Protocol

from pydantic import BaseModel, Field

from app.core.security import UserContext
from app.tools import BusinessTools, ToolResult, get_openai_tool_schemas
from app.tools.business import ToolData


class ToolHandler(Protocol):
    def __call__(self, arguments: dict[str, Any], *, user_context: UserContext) -> ToolResult: ...


class DispatchError(BaseModel):
    code: str
    message: str


class DispatchResult(BaseModel):
    success: bool
    data: ToolData | None = None
    error: DispatchError | None = None
    duration_ms: float
    # 内部可信证据，默认未知；不改变历史 B0 序列化协议。
    confirmed_not_committed: bool = Field(default=False, exclude=True)

    @classmethod
    def failure(
        cls, code: str, message: str, *, duration_ms: float = 0, confirmed_not_committed: bool = False,
    ) -> "DispatchResult":
        return cls(success=False, error=DispatchError(code=code, message=message),
                   duration_ms=duration_ms, confirmed_not_committed=confirmed_not_committed)


def _reject_nonfinite(value: str) -> None:
    raise ValueError("JSON 参数不能包含非有限数值")


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, tuple[dict[str, Any], ToolHandler]] = {}

    def register(self, name: str, schema: dict[str, Any], handler: ToolHandler) -> None:
        if name in self._tools:
            raise ValueError(f"工具已注册：{name}")
        if schema.get("type") != "function" or schema.get("function", {}).get("name") != name:
            raise ValueError("工具定义必须使用同名的 OpenAI function 格式")
        self._tools[name] = (deepcopy(schema), handler)

    def get_schemas(self) -> list[dict[str, Any]]:
        return [deepcopy(schema) for schema, _ in self._tools.values()]

    def dispatch(
        self, tool_name: str, raw_arguments: str, user_context: UserContext, *,
        operation_id: str | None = None,
        retrieval_scope=None,
    ) -> DispatchResult:
        started = perf_counter()
        entry = self._tools.get(tool_name)
        if entry is None:
            return DispatchResult.failure(
                "UNREGISTERED_TOOL", "该工具未注册。", duration_ms=(perf_counter() - started) * 1000
            )

        try:
            arguments = json.loads(raw_arguments, parse_constant=_reject_nonfinite)
            if not isinstance(arguments, dict):
                raise ValueError("工具参数必须为 JSON 对象")
        except (ValueError, TypeError, RecursionError):
            return DispatchResult.failure(
                "INVALID_ARGUMENTS", "工具参数必须是有效的 JSON 对象。",
                duration_ms=(perf_counter() - started) * 1000,
            )

        _, handler = entry
        if tool_name == "create_ticket" and operation_id is not None:
            result = handler(arguments, user_context=user_context, operation_id=operation_id)
        elif tool_name == "search_knowledge" and retrieval_scope is not None:
            result = handler(arguments, user_context=user_context, retrieval_scope=retrieval_scope)
        else:
            result = handler(arguments, user_context=user_context)
        return DispatchResult(**result.model_dump(), duration_ms=(perf_counter() - started) * 1000,
                              confirmed_not_committed=getattr(result, "confirmed_not_committed", False) is True)


def build_default_registry(business_tools: BusinessTools) -> ToolRegistry:
    registry = ToolRegistry()
    handlers = {
        "search_knowledge": business_tools.search_knowledge,
        "get_device": business_tools.get_device,
        "search_tickets": business_tools.search_tickets,
        "create_ticket": business_tools.create_ticket,
    }
    for schema in get_openai_tool_schemas():
        name = schema["function"]["name"]
        registry.register(name, schema, handlers[name])
    return registry
