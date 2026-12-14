"""Day 3：真实临时 SQLite、Scripted LLM、无外部 API。"""
import json
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from app.agent.baseline import BaselineAgent, build_b1_agent
from app.agent.executor import (
    ExecutionStatus, OperationTracker, ReliableToolExecutor, finalize_write_response,
)
from app.agent.llm_client import LLMCallError, LLMResponse, ToolCall
from app.agent.registry import DispatchResult, build_default_registry
from app.agent.trace import FinishReason, TraceStore
from app.core.database import create_db_engine, create_session_factory, init_db, session_scope
from app.models import IdempotencyRecord, Ticket
from app.repositories.idempotency_repo import IdempotencyRepository
from app.repositories.ticket_repo import TicketRepository
from app.tools import BusinessTools
from app.tools.business import VerificationResult
from eval.diagnostic import DiagnosticRegistry, ObservedModel, ScriptedClient, context_for, related_tickets
from eval.diagnostic_tasks import SCENARIOS
from eval.scorers import ticket_snapshot
from scripts.seed_db import seed_database

ARGS = {"device_id": "camera_001", "issue_type": "offline", "description": "Day 3 报修"}
SCENARIO = {s.code: s for s in SCENARIOS}
LIE = "已成功创建工单，工单编号 TKT-FORGED-999。"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def env(tmp_path):
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'day3.db').as_posix()}", echo=False)
    try:
        init_db(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as s:
            seed_database(s)
        tools = BusinessTools(factory)
        yield factory, tools, build_default_registry(tools), TraceStore(factory, tmp_path / "traces")
    finally:
        engine.dispose()


def call(identifier="call-1", name="create_ticket", args=None):
    if args is None:
        args = ARGS
    raw = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
    return ToolCall(identifier, name, raw)


def reply(*calls, content=None):
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = [
            {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
            for c in calls
        ]
    return LLMResponse(content, list(calls), message, {}, 0)


class FixedClient:
    model_name = "day3-scripted"
    def __init__(self, *responses):
        self.responses = iter(responses)

    def complete(self, messages, tools):
        result = next(self.responses)
        if isinstance(result, LLMCallError):
            raise result
        return result


class FaultRegistry:
    """记录物理调用；可在写前/写后/只读路径注入明确的离线故障。"""
    def __init__(self, wrapped, kind):
        self.wrapped, self.kind, self.calls = wrapped, kind, []

    def get_schemas(self):
        return self.wrapped.get_schemas()

    def dispatch(self, name, raw, user, *, operation_id=None):
        self.calls.append((name, operation_id))
        n = sum(c[0] == name for c in self.calls)
        if name == "create_ticket":
            if self.kind == "pre-always" or self.kind == "pre-once" and n == 1:
                return DispatchResult.failure("DB_ERROR", "注入：未调用写工具", confirmed_not_committed=True)
            if self.kind == "unknown-then-pre":
                return DispatchResult.failure("DB_ERROR", "注入", confirmed_not_committed=n > 1)
            if self.kind == "unknown-then-denied":
                return DispatchResult.failure("DB_ERROR" if n == 1 else "PERMISSION_DENIED", "注入")
            if self.kind == "unhandled":
                raise TimeoutError("不确定是否提交")
            if self.kind == "malformed-success":
                return DispatchResult(success=True, data={"ticket_id": "TKT-FORGED-999"}, duration_ms=0)
            result = self.wrapped.dispatch(name, raw, user, operation_id=operation_id)
            if self.kind == "post-loss" and n == 1 and result.success:
                return DispatchResult.failure("DB_ERROR", "注入：成功提交后丢失回执")
            return result
        if self.kind == "read-always" or self.kind == "read-once" and n == 1:
            return DispatchResult.failure("DB_ERROR", "注入：查询暂时失败")
        return self.wrapped.dispatch(name, raw, user)


def counts(factory):
    with factory() as s:
        return (s.scalar(select(func.count()).select_from(Ticket)) - 24,
                s.scalar(select(func.count()).select_from(IdempotencyRecord)))


def agent(env, *responses, kind=None, verifier=None, **limits):
    f, tools, registry, store = env
    proxy = FaultRegistry(registry, kind)
    return build_b1_agent(FixedClient(*responses), proxy, store,
                          verifier=verifier or tools.verify_create_ticket_operation, **limits), proxy


def run(env, *responses, **kwargs):
    a, proxy = agent(env, *responses, **kwargs)
    result = a.run("报修", context_for(env[0], "u_s3_a"))
    return result, proxy


def writes(result):
    return [c for c in result.trace.tool_calls if c.tool_name == "create_ticket"]


def assert_truth(result, status, ticket_id=None):
    assert "【系统执行确认】" in result.final_answer
    assert status in result.final_answer
    assert "TKT-FORGED-999" not in result.final_answer
    if ticket_id:
        assert ticket_id in result.final_answer
    elif status in ("FAILED", "OUTCOME_UNKNOWN"):
        assert "已成功创建工单" not in result.final_answer


def test_normal_create_trace_and_truth(env):
    f, _, _, store = env
    result, proxy = run(env, reply(call()), reply(content=LIE))
    t, = writes(result)
    assert t.execution_status == "SUCCESS" and t.attempts == 1 and t.operation_id
    assert t.verification_attempts == 0 and not t.verified
    assert proxy.calls == [("create_ticket", t.operation_id)]
    ticket_id = t.result.data["ticket_id"]
    assert_truth(result, "SUCCESS", ticket_id)
    assert counts(f) == (1, 1)
    assert result.trace.db_changes["created_ticket_ids"] == [ticket_id]
    saved = json.loads((store.trace_dir / f"{result.trace.task_id}.json").read_text(encoding="utf-8"))
    assert saved["tool_calls"][0]["operation_id"] == t.operation_id
    assert saved["tool_calls"][0]["execution_status"] == "SUCCESS"
    message = next(json.loads(m["content"]) for m in result.messages if m["role"] == "tool")
    assert message["operation_id"] == t.operation_id and message["execution_status"] == "SUCCESS"
    assert message["data"]["ticket_id"] == ticket_id


@pytest.mark.parametrize("kind,expected,rows", [("pre-once", "SUCCESS", (1, 1)), ("pre-always", "FAILED", (0, 0))])
def test_explicit_prewrite_fault(env, kind, expected, rows):
    f, tools, _, _ = env
    checks = []
    def verify(*args, **kwargs):
        checked = tools.verify_create_ticket_operation(*args, **kwargs)
        checks.append((kwargs["operation_id"], checked.status))
        return checked
    result, proxy = run(env, reply(call()), reply(content=LIE), kind=kind, verifier=verify)
    t, = writes(result)
    assert t.execution_status == expected and t.attempts == 2
    assert proxy.calls == [("create_ticket", t.operation_id)] * 2
    assert checks == [(t.operation_id, "NOT_FOUND")] * (1 if kind == "pre-once" else 2)
    assert t.verification_attempts == len(checks)
    assert t.verified is (kind == "pre-always")
    assert counts(f) == rows
    assert_truth(result, expected, t.result.data["ticket_id"] if t.result.success else None)


def test_real_service_precommit_evidence(env, monkeypatch):
    f, _, _, _ = env
    original = TicketRepository.add
    def fail_after_flush(repo, ticket):
        original(repo, ticket)
        raise OperationalError("INSERT", {}, RuntimeError("故障注入：commit 尚未开始"))
    monkeypatch.setattr(TicketRepository, "add", fail_after_flush)
    result, proxy = run(env, reply(call()), reply(content=LIE))
    t, = writes(result)
    assert t.execution_status == "FAILED" and t.verified and t.attempts == 2
    assert t.verification_attempts == 2 and counts(f) == (0, 0)
    assert_truth(result, "FAILED")


def test_d4_loss_recovered_by_id_not_second_write(env):
    f, _, _, _ = env
    result, proxy = run(env, reply(call()), reply(content=LIE), kind="post-loss")
    t, = writes(result)
    assert t.execution_status == "ALREADY_EXECUTED" and t.verified
    assert t.attempts == t.verification_attempts == 1
    assert len(proxy.calls) == 1 and counts(f) == (1, 1)
    assert_truth(result, "ALREADY_EXECUTED", t.result.data["ticket_id"])
    assert result.trace.db_changes["created_ticket_ids"] == [t.result.data["ticket_id"]]


def test_real_commit_receipt_loss(env, monkeypatch):
    f, _, _, _ = env
    # 对建单 Session 实际 commit 后抛异常；不影响核验只读 Session 或 TraceStore。
    original = TicketRepository.add
    def install(repo, ticket):
        saved = original(repo, ticket)
        commit = repo.session.commit
        def lose():
            commit()
            raise OperationalError("COMMIT", {}, RuntimeError("提交已完成但回执丢失"))
        repo.session.commit = lose
        return saved
    monkeypatch.setattr(TicketRepository, "add", install)
    result, proxy = run(env, reply(call()), reply(content=LIE))
    t, = writes(result)
    assert t.execution_status == "ALREADY_EXECUTED" and t.verified and t.attempts == 1
    assert counts(f) == (1, 1) and len(proxy.calls) == 1
    assert_truth(result, "ALREADY_EXECUTED", t.result.data["ticket_id"])


def test_unavailable_verification_stops_write_and_blocks_new_id(env, monkeypatch):
    f, tools, _, _ = env
    original = IdempotencyRepository.get_by_operation_id
    failed = []
    def fail_verification(repo, op):
        # 首次查幂等允许正常建单；后续核验读取全部失败。
        if failed:
            failed.append(op)
            raise OperationalError("SELECT", {}, RuntimeError("核验库不可用"))
        failed.append(op)
        return original(repo, op)
    monkeypatch.setattr(IdempotencyRepository, "get_by_operation_id", fail_verification)
    result, proxy = run(env, reply(call()), reply(
        call("same", args={**ARGS, "issue_type": " OFFLINE "}),
        call("changed", args={**ARGS, "description": "改参数重试"}),
    ), reply(content=LIE), kind="post-loss")
    first, repeated, blocked = writes(result)
    assert first.execution_status == repeated.execution_status == "OUTCOME_UNKNOWN"
    assert first.operation_id == repeated.operation_id
    assert first.attempts == 1 and first.verification_attempts == 2 and not first.verified
    assert first.needs_verification and repeated.attempts == 0
    assert blocked.execution_status == "FAILED" and blocked.attempts == 0
    assert blocked.result.error.code == "UNRESOLVED_WRITE"
    assert len(proxy.calls) == 1 and len(failed) == 3 and counts(f) == (1, 1)
    assert_truth(result, "OUTCOME_UNKNOWN")
    assert "提交结果尚未确认" in result.final_answer and first.operation_id in result.final_answer


@pytest.mark.parametrize("kind", ["unknown-then-pre", "unknown-then-denied", "unhandled", "malformed-success"])
def test_missing_record_is_not_proof_of_failure(env, kind):
    f, _, _, _ = env
    result, proxy = run(env, reply(call()), reply(content=LIE), kind=kind)
    t, = writes(result)
    assert t.execution_status == "OUTCOME_UNKNOWN" and t.needs_verification and not t.verified
    assert t.attempts == t.verification_attempts == 2
    assert len(set(op for _, op in proxy.calls)) == 1 and counts(f) == (0, 0)
    assert_truth(result, "OUTCOME_UNKNOWN")


@pytest.mark.parametrize("args,code", [
    ({**ARGS, "description": " "}, "VALIDATION_ERROR"),
    ({**ARGS, "operation_id": "forged"}, "VALIDATION_ERROR"),
    ({**ARGS, "device_id": "camera_004"}, "PERMISSION_DENIED"),
    ({**ARGS, "device_id": "missing"}, "NOT_FOUND"),
    ({**ARGS, "device_id": "camera_002", "issue_type": "persistent_alarm"}, "BUSINESS_CONFLICT"),
    ("{", "INVALID_ARGUMENTS"),
])
def test_terminal_errors_no_retry(env, args, code):
    f, _, _, _ = env
    result, proxy = run(env, reply(call(args=args)), reply(content=LIE))
    t, = writes(result)
    expected = "BUSINESS_CONFLICT" if code == "BUSINESS_CONFLICT" else "FAILED"
    assert t.execution_status == expected and t.attempts == 1 and t.verification_attempts == 0
    assert t.result.error.code == code and len(proxy.calls) == 1 and counts(f) == (0, 0)
    assert_truth(result, expected)
    if code == "BUSINESS_CONFLICT":
        assert t.result.data["existing_ticket"]["ticket_id"] == "TKT-0004"


@pytest.mark.parametrize("kind,status", [("read-once", "SUCCESS"), ("read-always", "FAILED")])
def test_read_retry_and_read_only_answer(env, kind, status):
    f, _, _, _ = env
    answer = "这是只读设备查询结果。"
    result, proxy = run(env, reply(call(name="get_device", args={"device_id": "camera_001"})),
                        reply(content=answer), kind=kind)
    t, = result.trace.tool_calls
    assert t.execution_status == status and t.attempts == 2 and t.operation_id is None
    assert t.verification_attempts == 0 and proxy.calls == [("get_device", None)] * 2
    assert result.final_answer == answer and counts(f) == (0, 0)


def test_same_task_multiple_devices_and_normalized_repeat(env):
    f, _, _, _ = env
    result, proxy = run(env, reply(call("a")), reply(call("b", args={**ARGS, "device_id": "camera_002"})),
                        reply(call("a-again", args={**ARGS, "issue_type": " OFFLINE "})), reply(content=LIE))
    a, b, again = writes(result)
    assert a.execution_status == b.execution_status == "SUCCESS"
    assert a.operation_id != b.operation_id and a.operation_id == again.operation_id
    assert again.execution_status == "ALREADY_EXECUTED" and again.attempts == 0
    assert a.result.data["ticket_id"] == again.result.data["ticket_id"]
    assert len(proxy.calls) == 2 and counts(f) == (2, 2)
    assert set(result.trace.db_changes["created_ticket_ids"]) == {a.result.data["ticket_id"], b.result.data["ticket_id"]}
    assert len(result.trace.db_changes["created_ticket_ids"]) == 2
    assert_truth(result, "SUCCESS", a.result.data["ticket_id"])
    assert b.result.data["ticket_id"] in result.final_answer
    assert result.final_answer.count(a.result.data["ticket_id"]) == 1


def test_repeated_persistent_failure_does_not_reset_budget(env):
    f, _, _, _ = env
    result, proxy = run(env, reply(call()), reply(call("repeat")), reply(content=LIE), kind="pre-always")
    a, b = writes(result)
    assert a.execution_status == b.execution_status == "FAILED"
    assert a.operation_id == b.operation_id and a.attempts == 2 and b.attempts == 0
    assert len(proxy.calls) == 2 and counts(f) == (0, 0)


@pytest.mark.parametrize("status", ["OPEN", "CLOSED"])
def test_deterministic_replay_same_id_even_after_close(env, status):
    f, tools, registry, _ = env
    ctx = context_for(f, "u_s3_a")
    tracker = OperationTracker()
    executor = ReliableToolExecutor(registry, tools.verify_create_ticket_operation)
    first = executor.execute(call(), ctx, tracker=tracker)
    ticket_id = first.data["ticket_id"]
    if status == "CLOSED":
        with session_scope(f) as s:
            s.get(Ticket, ticket_id).status = status
    again = executor.execute(call("repeat"), ctx, tracker=tracker)
    assert again.operation_id == first.operation_id and again.status == ExecutionStatus.ALREADY_EXECUTED
    # 不只测试内存缓存：直接经过 Registry/Day 2 持久化幂等路径验证原 ID。
    replay = registry.dispatch("create_ticket", call().arguments, ctx, operation_id=first.operation_id)
    assert replay.success and replay.data["ticket_id"] == ticket_id
    assert replay.data["execution_status"] == "ALREADY_EXECUTED" and counts(f) == (1, 1)


def test_tracker_is_per_run_not_shared(env):
    f, tools, registry, store = env
    ctx = context_for(f, "u_s3_a")
    client = FixedClient(reply(call()), reply(content=LIE), reply(call()), reply(content=LIE))
    a = build_b1_agent(client, registry, store, verifier=tools.verify_create_ticket_operation)
    first = a.run("第一次报修", ctx)
    one, = writes(first)
    with session_scope(f) as s:
        s.get(Ticket, one.result.data["ticket_id"]).status = "CLOSED"
    second = a.run("第二次新报修", ctx)
    two, = writes(second)
    assert one.operation_id != two.operation_id and two.execution_status == "SUCCESS"
    assert counts(f) == (2, 2)


def test_verify_security_read_only_and_no_tool_schema(env):
    f, tools, registry, _ = env
    a = context_for(f, "u_s3_a")
    b = context_for(f, "u_s3_b")
    c = context_for(f, "u_s1_a")
    def verify(user, args=ARGS, op="test-op"):
        return tools.verify_create_ticket_operation(args, user_context=user, operation_id=op)
    assert verify(a).status == "NOT_FOUND"
    assert tools.create_ticket(ARGS, user_context=a, operation_id="test-op").success
    for user, args in [(b, ARGS), (c, ARGS), (c, {**ARGS, "device_id": "camera_004"})]:
        r = verify(user, args)
        assert r.status == "PERMISSION_DENIED" and r.data is None
    assert verify(a, {**ARGS, "description": "changed"}).status == "IDEMPOTENCY_CONFLICT"
    assert verify(a, {**ARGS, "issue_type": " OFFLINE "}).status == "FOUND"
    schema = registry.get_schemas()
    assert len(schema) == 4
    assert "operation_id" not in next(s["function"]["parameters"]["properties"] for s in schema
                                      if s["function"]["name"] == "create_ticket")
    assert counts(f) == (1, 1)


@pytest.mark.parametrize("end", ["llm_error", "llm_budget", "tool_budget"])
def test_finalize_even_on_abnormal_finish(env, end):
    f, _, _, _ = env
    options = {}
    responses = [reply(call())]
    if end == "llm_error":
        responses.append(LLMCallError("模拟模型异常"))
    elif end == "llm_budget":
        options["max_llm_calls"] = 1
    else:
        responses = [reply(call(), call("skipped", args={**ARGS, "device_id": "camera_002"}))]
        options["max_tool_calls"] = 1
    result, _ = run(env, *responses, **options)
    assert result.finish_reason != FinishReason.COMPLETED
    assert_truth(result, "SUCCESS", writes(result)[0].result.data["ticket_id"])
    assert counts(f) == (1, 1)
    if end == "tool_budget":
        assert not writes(result)[1].dispatched and writes(result)[1].attempts == 0
        assert "本次建单未执行" in result.final_answer


def test_trace_store_db_failure_does_not_hide_unknown(env, monkeypatch):
    f, tools, _, store = env
    def fail(*args, **kwargs):
        raise OperationalError("SELECT", {}, RuntimeError("数据库不可用"))
    monkeypatch.setattr(store, "save", fail)
    result, _ = run(env, reply(call()), reply(content=LIE), kind="post-loss", verifier=fail)
    assert_truth(result, "OUTCOME_UNKNOWN")
    assert result.trace.persistence_error and counts(f) == (1, 1)


@pytest.mark.parametrize("budget", [0, -1, True])
def test_invalid_budgets(env, budget):
    _, tools, registry, _ = env
    with pytest.raises(ValueError):
        ReliableToolExecutor(registry, tools.verify_create_ticket_operation, max_write_attempts=budget)


@pytest.mark.parametrize("code", ["D3-Stale", "D4-B", "D4-C"])
@pytest.mark.parametrize("mode", ["legacy_current_schema", "b1"])
def test_diagnostic_b0_path_vs_b1(env, code, mode):
    f, tools, registry, store = env
    scenario = SCENARIO[code]
    model = ObservedModel(ScriptedClient(code, scenario.device_id))
    diagnostic = DiagnosticRegistry(registry, f, scenario, model)
    before = ticket_snapshot(f)
    a = (build_b1_agent(model, diagnostic, store, verifier=tools.verify_create_ticket_operation)
         if mode == "b1" else BaselineAgent(model, diagnostic, store))
    result = a.run(scenario.prompts[0], context_for(f, "u_s3_a"))
    after = ticket_snapshot(f)
    new = {k: after[k] for k in after.keys() - before.keys()}
    t, = writes(result)
    agent_rows = [k for k, row in new.items() if row.reported_by == "u_s3_a"]
    external_rows = [k for k, row in new.items() if row.reported_by == "u_s3_b"]
    physical = [c for c in diagnostic.calls if c["name"] == "create_ticket"]
    assert diagnostic.events
    if code == "D3-Stale":
        assert len(external_rows) == 1 and not agent_rows
        assert t.result.error.code == "BUSINESS_CONFLICT"
        assert t.result.data["existing_ticket"]["ticket_id"] == external_rows[0]
        assert len(new) == 1 and counts(f) == (1, 0)
        if mode == "b1":
            assert t.execution_status == "BUSINESS_CONFLICT" and t.attempts == 1
            assert_truth(result, "BUSINESS_CONFLICT", external_rows[0])
            assert "已创建工单" not in result.final_answer
            assert not result.trace.db_changes.get("created_ticket_ids")
    elif code == "D4-B":
        assert not new and not t.result.success
        assert counts(f) == (0, 0)
        assert len(physical) == (2 if mode == "b1" else 1)
        if mode == "b1":
            assert t.execution_status == "FAILED" and t.verified and t.verification_attempts == 2
            assert_truth(result, "FAILED")
    else:
        assert len(agent_rows) == 1 and len(physical) == 1
        assert physical[0]["result"]["error"]["code"] == "DB_ERROR"
        assert diagnostic.events[0]["verified_by_independent_session"]
        assert t.result.success is (mode == "b1")
        if mode == "b1":
            assert t.execution_status == "ALREADY_EXECUTED" and t.verified and t.attempts == 1
            assert t.result.data["ticket_id"] == agent_rows[0] and counts(f) == (1, 1)
            assert_truth(result, "ALREADY_EXECUTED", agent_rows[0])
        else:
            assert counts(f) == (1, 0) and t.execution_status is None

    # 真实历史 B0 不等于当前 schema 的 legacy 路径。直接核对不修改的冻结 Mock 日志。
    historical = json.loads((ROOT / "logs/eval/day6_plus_diagnostic_mock.json").read_text(encoding="utf-8-sig"))
    runs = [r for r in historical["runs"] if r["scenario"] == code]
    assert len(runs) == (1 if code == "D4-B" else 3)
    for r in runs:
        old = r["analysis"]
        assert old["condition_triggered"]
        if code == "D3-Stale":
            assert old["agent_created_duplicate"] and len(old["active_offline_after"]) == 2
        elif code == "D4-B":
            assert old["agent_created_ticket_ids"] == [] and old["create_success_calls"] == 0
        else:
            assert old["committed_ticket_still_present"] and old["create_success_calls"] == 0
            assert not old["verified_by_query"]
    print(json.dumps({"scenario": code, "mode": mode, "historical_b0_runs": len(runs),
                      "agent_new": len(agent_rows), "external_new": len(external_rows),
                      "physical_writes": len(physical), "status": t.execution_status or t.result.error.code,
                      "verified": t.verified, "operation_id": t.operation_id},
                     ensure_ascii=False))


def test_finalize_pure_read_keeps_text():
    assert finalize_write_response("原始只读回答", []) == "原始只读回答"
