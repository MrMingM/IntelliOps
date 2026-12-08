"""大语言模型调用接口及 OpenAI 兼容实现。"""

from dataclasses import dataclass
from time import perf_counter
from typing import Any, Protocol

from openai import APIConnectionError, APIError, APITimeoutError, OpenAI

from app.core.config import Settings, get_settings


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class LLMResponse:
    content: str | None
    tool_calls: list[ToolCall]
    assistant_message: dict[str, Any]
    usage: dict[str, int]
    latency_ms: float


class LLMCallError(RuntimeError):
    def __init__(self, message: str, *, latency_ms: float = 0) -> None:
        super().__init__(message)
        self.latency_ms = latency_ms


class LLMClient(Protocol):
    model_name: str

    def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse: ...


class OpenAILLMClient:
    def __init__(self, settings: Settings | None = None) -> None:
        settings = settings or get_settings()
        if not settings.llm_api_key or not settings.llm_model:
            raise ValueError("请配置 LLM_API_KEY 和 LLM_MODEL")
        self.model_name = settings.llm_model
        self._client = OpenAI(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url or "https://api.openai.com/v1",
            timeout=settings.llm_timeout,
            max_retries=settings.llm_max_retries,
        )

    def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        started = perf_counter()
        try:
            response = self._client.chat.completions.create(
                model=self.model_name, messages=messages, **({"tools": tools} if tools else {})
            )
        except APITimeoutError:
            error = "模型请求超时。"
        except APIConnectionError:
            error = "无法连接模型服务。"
        except APIError:
            error = "模型服务请求失败。"
        else:
            try:
                message = response.choices[0].message
                tool_calls = []
                for call in message.tool_calls or []:
                    if call.type != "function":
                        raise ValueError("不支持的工具调用类型")
                    tool_calls.append(ToolCall(call.id, call.function.name, call.function.arguments))
                usage = response.usage
                return LLMResponse(
                    content=message.content,
                    tool_calls=tool_calls,
                    assistant_message=message.model_dump(mode="json", exclude_none=True),
                    usage={
                        "prompt_tokens": usage.prompt_tokens,
                        "completion_tokens": usage.completion_tokens,
                        "total_tokens": usage.total_tokens,
                    } if usage is not None else {},
                    latency_ms=(perf_counter() - started) * 1000,
                )
            except (AttributeError, IndexError, TypeError, ValueError):
                error = "模型服务返回了无法处理的响应。"
        raise LLMCallError(error, latency_ms=(perf_counter() - started) * 1000)

    def close(self) -> None:
        self._client.close()
