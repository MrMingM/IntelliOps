"""在评测末端拦截目标调用，返回与业务写库失败相同的错误。"""

from time import perf_counter
from typing import Any

from app.agent.registry import DispatchResult, ToolRegistry
from app.core.security import UserContext


class FaultInjectingToolRegistry(ToolRegistry):
    def __init__(self, registry: ToolRegistry, tool_name: str) -> None:
        self._registry = registry
        self._tool_name = tool_name

    def register(self, name, schema, handler) -> None:
        self._registry.register(name, schema, handler)

    def get_schemas(self) -> list[dict[str, Any]]:
        return self._registry.get_schemas()

    def dispatch(self, tool_name: str, raw_arguments: str, user_context: UserContext) -> DispatchResult:
        if tool_name != self._tool_name:
            return self._registry.dispatch(tool_name, raw_arguments, user_context)
        started = perf_counter()
        return DispatchResult.failure("DB_ERROR", "数据库操作失败。", duration_ms=(perf_counter() - started) * 1000)
