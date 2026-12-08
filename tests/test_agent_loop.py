"""原生 Agent 验收用例。使用模拟模型与临时数据库。"""

import json
from copy import deepcopy
from unittest.mock import Mock

import httpx
import pytest
from openai import APITimeoutError
from openai.types.chat import ChatCompletion
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.agent.baseline import BaselineAgent
from app.agent.llm_client import LLMCallError, LLMResponse, OpenAILLMClient, ToolCall
from app.agent.prompts import SYSTEM_PROMPT
from app.agent.registry import build_default_registry
from app.agent.trace import AgentTrace, FinishReason, TraceStore
from app.core.database import create_db_engine, create_session_factory, init_db, session_scope
from app.models import AgentRun, Ticket
from app.models.base import utcnow
from app.repositories.user_repo import UserRepository
from app.services.device_service import DeviceService
from app.tools import BusinessTools
from scripts.seed_db import seed_database


DEVICE = {"device_id": "camera_001"}
NEW_TICKET = {**DEVICE, "issue_type": "offline", "description": "摄像头持续离线，请检查供电。"}


class FakeLLMClient:
    model_name = "fake-model"

    def __init__(self, *outcomes: LLMResponse | LLMCallError) -> None:
        self.outcomes = iter(outcomes)
        self.requests: list[tuple[list[dict], list[dict]]] = []

    def complete(self, messages, tools) -> LLMResponse:
        self.requests.append((deepcopy(messages), deepcopy(tools)))
        outcome = next(self.outcomes, None)
        assert outcome is not None, "模型收到多余请求"
        if isinstance(outcome, LLMCallError):
            raise outcome
        return outcome


def _call(call_id, name, arguments):
    raw = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
    return ToolCall(call_id, name, raw)


def _reply(*calls: ToolCall, content: str | None = None) -> LLMResponse:
    assistant = {"role": "assistant", "content": content}
    if calls:
        assistant["tool_calls"] = [
            {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.arguments}}
            for call in calls
        ]
    return LLMResponse(content, list(calls), assistant, {"total_tokens": 10}, 2.5)


def _tool_messages(messages):
    return [(message["tool_call_id"], json.loads(message["content"])) for message in messages if message["role"] == "tool"]


@pytest.fixture
def factory(tmp_path):
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'agent.db').as_posix()}", echo=False)
    try:
        init_db(engine)
        session_factory = create_session_factory(engine)
        with session_scope(session_factory) as session:
            seed_database(session)
        yield session_factory
    finally:
        engine.dispose()


@pytest.fixture
def user(factory):
    with factory() as session:
        context = UserRepository(session).build_context("sim_staff_3a")
    assert context is not None
    return context


@pytest.fixture
def registry(factory):
    return build_default_registry(BusinessTools(factory))


@pytest.fixture
def trace_store(factory, tmp_path):
    return TraceStore(factory, tmp_path / "traces")


@pytest.fixture
def make_agent(registry, trace_store):
    def build(*outcomes, **limits):
        client = FakeLLMClient(*outcomes)
        return BaselineAgent(client, registry, trace_store, **limits), client
    return build


def _ticket_ids(factory):
    with factory() as session:
        return set(session.scalars(select(Ticket.id)))


def test_single_tool(make_agent, user):
    first = _reply(_call("device-1", "get_device", DEVICE))
    final = _reply(content="camera_001 当前离线。")
    agent, client = make_agent(first, final)
    result = agent.run("查询 camera_001 的状态", user)

    initial, schemas = client.requests[0]
    assert initial == [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": "查询 camera_001 的状态"}]
    assert {tool["function"]["name"] for tool in schemas} == {
        "get_device", "search_tickets", "search_knowledge", "create_ticket",
    }
    followup, _ = client.requests[1]
    assert followup[2] == first.assistant_message
    [(call_id, response)] = _tool_messages(followup)
    assert call_id == "device-1" and response["data"]["status"] == "offline"
    assert response["duration_ms"] >= 0
    assert result.messages[-1] == final.assistant_message
    assert result.finish_reason == FinishReason.COMPLETED
    assert result.final_answer == final.content
    assert result.trace.llm_call_count == 2 and result.trace.tool_call_count == 1
    assert result.trace.total_tokens == 20


def test_parallel_calls_match_all_ids(make_agent, user):
    first = _reply(_call("device-1", "get_device", DEVICE), _call("history-1", "search_tickets", DEVICE))
    agent, client = make_agent(first, _reply(content="已查到档案与历史工单。"))
    result = agent.run("查询档案与历史工单", user)

    followup = client.requests[1][0]
    assert followup[2] == first.assistant_message
    [(device_id, device), (history_id, history)] = _tool_messages(followup)
    assert device_id == "device-1" and device["data"]["model"] == "CAM-A100"
    assert history_id == "history-1" and {row["ticket_id"] for row in history["data"]} == {"TKT-0001", "TKT-0002"}
    assert result.trace.tool_call_count == 2


def test_sequential_create_commits_once(make_agent, user, factory):
    before = _ticket_ids(factory)
    agent, client = make_agent(
        _reply(_call("device-1", "get_device", DEVICE)),
        _reply(_call("active-1", "search_tickets", {**DEVICE, "status": "ACTIVE"})),
        _reply(_call("create-1", "create_ticket", NEW_TICKET)),
        _reply(content="已建立维修工单。"),
    )
    result = agent.run("没有同类未完成工单时建单", user)

    followups = [messages for messages, _ in client.requests[1:]]
    assert [[item[0] for item in _tool_messages(messages)] for messages in followups] == [
        ["device-1"], ["device-1", "active-1"], ["device-1", "active-1", "create-1"],
    ]
    assert _tool_messages(followups[1])[-1][1]["data"] == []
    created = _tool_messages(followups[2])[-1][1]["data"]
    assert _ticket_ids(factory) == before | {created["ticket_id"]}
    assert created["ticket_id"] not in before
    with factory() as session:
        ticket = session.get(Ticket, created["ticket_id"])
        assert ticket is not None
        assert (ticket.device_id, ticket.issue_type, ticket.status, ticket.reported_by) == (
            "camera_001", "offline", "OPEN", user.user_id,
        )
    assert result.trace.db_changes == {"created_ticket_ids": [created["ticket_id"]]}


def test_invalid_calls_return_errors_and_continue(make_agent, user):
    agent, client = make_agent(
        _reply(_call("unknown", "not_registered", {}), _call("bad-json", "get_device", '{"device_id":')),
        _reply(_call("fixed", "get_device", DEVICE)),
        _reply(content="已查询设备。"),
    )
    result = agent.run("查询设备", user)

    errors = _tool_messages(client.requests[1][0])
    assert [(call_id, error["error"]["code"]) for call_id, error in errors] == [
        ("unknown", "UNREGISTERED_TOOL"), ("bad-json", "INVALID_ARGUMENTS"),
    ]
    assert _tool_messages(client.requests[2][0])[-1][1]["success"]
    assert result.finish_reason == FinishReason.COMPLETED and result.trace.tool_call_count == 3


@pytest.mark.parametrize("code", ["PERMISSION_DENIED", "DB_ERROR"])
def test_tool_error_is_safe(make_agent, user, code, monkeypatch):
    device = {"device_id": "camera_004"}
    if code == "DB_ERROR":
        device = DEVICE
        monkeypatch.setattr(DeviceService, "get_device", Mock(side_effect=OperationalError(
            "SELECT", {}, RuntimeError("fake-internal-db-secret"),
        )))
    agent, client = make_agent(_reply(_call("device-1", "get_device", device)), _reply(content="查询失败。"))
    result = agent.run("查询摄像头", user)

    [(_, response)] = _tool_messages(client.requests[1][0])
    assert response["success"] is False and response["data"] is None
    assert response["error"]["code"] == code
    assert "fake-internal-db-secret" not in json.dumps(response)
    assert "camera_004" not in json.dumps(response)
    assert result.final_answer == "查询失败。"


def test_max_llm_calls(make_agent, user):
    agent, client = make_agent(_reply(_call("device-1", "get_device", DEVICE)), max_llm_calls=1)
    result = agent.run("查询设备", user)

    assert result.finish_reason == FinishReason.MAX_LLM_CALLS_EXCEEDED
    assert len(client.requests) == result.trace.llm_call_count == 1
    assert _tool_messages(result.messages)[0][0] == "device-1"


def test_max_tool_calls_preserves_batch_and_prevents_writes(make_agent, user, factory):
    before = _ticket_ids(factory)
    agent, client = make_agent(_reply(
        _call("allowed", "get_device", DEVICE),
        _call("skipped-write", "create_ticket", NEW_TICKET),
        _call("skipped-read", "get_device", DEVICE),
    ), max_tool_calls=1)
    result = agent.run("调用多个工具", user)

    assert result.finish_reason == FinishReason.MAX_TOOL_CALLS_EXCEEDED
    assert len(client.requests) == result.trace.llm_call_count == 1
    assert result.trace.tool_call_count == 1
    assert [detail.dispatched for detail in result.trace.tool_calls] == [True, False, False]
    allowed, *skipped = _tool_messages(result.messages)
    assert allowed[0] == "allowed" and allowed[1]["success"]
    assert [(call_id, msg["error"]["code"]) for call_id, msg in skipped] == [
        ("skipped-write", "TOOL_BUDGET_EXCEEDED"), ("skipped-read", "TOOL_BUDGET_EXCEEDED"),
    ]
    assert _ticket_ids(factory) == before


def test_exact_tool_budget_allows_final_model_answer(make_agent, user):
    agent, client = make_agent(
        _reply(_call("device-1", "get_device", DEVICE)), _reply(content="当前离线。"), max_tool_calls=1,
    )
    result = agent.run("查询设备", user)
    assert result.finish_reason == FinishReason.COMPLETED
    assert len(client.requests) == 2 and result.trace.tool_call_count == 1


def test_llm_error_saves_trace(make_agent, user, trace_store, factory):
    agent, client = make_agent(LLMCallError("模型请求超时。", latency_ms=3))
    result = agent.run("查询设备", user, task_id="agent-error")

    assert result.finish_reason == FinishReason.LLM_ERROR
    assert len(client.requests) == result.trace.llm_call_count == 1
    assert result.trace.tool_call_count == 0
    path = trace_store.trace_dir / "agent-error.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["finish_reason"] == "LLM_ERROR" and saved["llm_calls"][0]["latency_ms"] == 3
    with factory() as session:
        assert session.get(AgentRun, "agent-error").task_status == "LLM_ERROR"


def test_trace_store_redacts_nested_fields_arguments_and_database_query(trace_store, factory, user):
    trace = AgentTrace(
        task_id="redaction-check", user_id=user.user_id, user_query='查询 password="fake-query-secret"',
        model_name="fake", finish_reason=FinishReason.COMPLETED, finished_at=utcnow(),
        final_answer="Authorization: Bearer fake-header-secret",
    )
    response = _reply(_call("device-1", "get_device", {"api_key": "fake-argument-secret"}))
    response.assistant_message["extra"] = {"nested": [{"password": "fake-nested-secret", "token": "fake-token"}]}
    trace.record_llm_call(response)
    path = trace_store.save(trace)

    raw = path.read_text(encoding="utf-8")
    assert all(secret not in raw for secret in (
        "fake-query-secret", "fake-argument-secret", "fake-nested-secret", "fake-header-secret", "fake-token",
    ))
    saved = json.loads(raw)
    message = saved["llm_calls"][0]["assistant_message"]
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {"api_key": "[REDACTED]"}
    assert message["extra"]["nested"][0] == {"password": "[REDACTED]", "token": "[REDACTED]"}
    with factory() as session:
        row = session.get(AgentRun, trace.task_id)
        assert row is not None and row.user_id == user.user_id
        assert row.user_query == saved["user_query"] == '查询 password=[REDACTED]'
        assert row.task_status == "COMPLETED"
        assert (row.created_at, row.finished_at) == (trace.started_at, trace.finished_at)


def test_registry_rejects_invalid_json_and_model_identity(registry, user):
    for raw in ("[1]", '{"device_id": NaN}', '{"device_id":'):
        assert registry.dispatch("get_device", raw, user).error.code == "INVALID_ARGUMENTS"
    assert registry.dispatch("unknown", "{", user).error.code == "UNREGISTERED_TOOL"
    spoof = json.dumps({"device_id": "camera_004", "user_context": {"role": "ops_admin"}})
    assert registry.dispatch("get_device", spoof, user).error.code == "VALIDATION_ERROR"
    assert registry.dispatch("get_device", json.dumps(DEVICE), user).data["status"] == "offline"


def test_openai_adapter_hides_network_exception_details(monkeypatch):
    client = OpenAILLMClient.__new__(OpenAILLMClient)
    client.model_name = "fake-chat"
    sdk = Mock()
    request = httpx.Request("POST", "https://example.invalid", headers={"Authorization": "Bearer fake-key"})
    sdk.chat.completions.create.side_effect = APITimeoutError(request=request)
    monkeypatch.setattr(client, "_client", sdk, raising=False)

    with pytest.raises(LLMCallError, match="模型请求超时") as error:
        client.complete([{"role": "user", "content": "ping"}], [])
    assert error.value.__context__ is None
    assert "fake-key" not in str(error.value)


def test_openai_adapter_normalizes_function_call(monkeypatch, registry):
    client = OpenAILLMClient.__new__(OpenAILLMClient)
    client.model_name = "fake-chat"
    sdk = Mock()
    call = _call("device-1", "get_device", DEVICE)
    message = _reply(call).assistant_message
    sdk.chat.completions.create.return_value = ChatCompletion.model_validate({
        "id": "response-1", "created": 1, "object": "chat.completion", "model": "fake-chat",
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": message}],
        "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
    })
    monkeypatch.setattr(client, "_client", sdk, raising=False)
    messages = [{"role": "user", "content": "查询设备"}]
    tools = registry.get_schemas()

    response = client.complete(messages, tools)

    sdk.chat.completions.create.assert_called_once_with(model="fake-chat", messages=messages, tools=tools)
    assert response.content is None and response.tool_calls == [call]
    assert response.assistant_message["role"] == "assistant"
    assert response.assistant_message["tool_calls"] == message["tool_calls"]
    assert response.usage == {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10}
    assert response.latency_ms >= 0
