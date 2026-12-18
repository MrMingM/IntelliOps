"""Day 5: scripted model, real temporary SQLite, no external API calls."""
import json

import pytest
from sqlalchemy import func, select

from app.agent.executor import ReliableToolExecutor
from app.agent.llm_client import LLMCallError
from app.agent.policy import (
    PolicyContext, PolicyDecisionType, PolicyEngine, PolicyTaskConfig,
    ProposedToolCall, TaskMode, evaluation, build_default_policy_engine,
)
from app.agent.trace import FinishReason
from app.agent.workflow import LangGraphAgent, build_m1_agent
from app.models import Ticket
from app.tools.business import VerificationResult
from eval.diagnostic import context_for
from test_day3_executor import env, ARGS, LIE, call, reply, FixedClient, counts, writes
from test_day4_policy import EvidenceRegistry, get, create, search, decisions

WRITE = PolicyTaskConfig(task_mode=TaskMode.TICKET_WRITE)
EVIDENCE = PolicyTaskConfig(task_mode=TaskMode.TICKET_WRITE, require_evidence=True)


def make_agent(env, *responses, kind=None, verifier=None, models=(), **limits):
    _, tools, registry, store = env
    proxy = EvidenceRegistry(registry, kind, models)
    agent = build_m1_agent(
        FixedClient(*responses), proxy, store,
        verifier=verifier if verifier is not None else tools.verify_create_ticket_operation,
        **limits,
    )
    return agent, proxy


def run(env, *responses, config=None, user="u_s3_a", **kwargs):
    agent, proxy = make_agent(env, *responses, **kwargs)
    result = agent.run("Day 5 离线测试", context_for(env[0], user), policy_config=config)
    assert json.loads(json.dumps(agent.last_state, ensure_ascii=False)) == agent.last_state
    assert agent.last_state["finish_reason"] == result.finish_reason.value
    assert agent.last_state["final_answer"] == result.final_answer
    return result, proxy, agent


def assert_no_fake_success(result):
    assert "TKT-FORGED-999" not in result.final_answer
    assert "已成功创建工单" not in result.final_answer


def assert_tool_message_protocol(result):
    """Each completed batch sent back to the model has exactly one response per call ID."""
    pending = []
    for msg in result.messages:
        if msg["role"] == "assistant":
            assert pending == []
            pending = [c["id"] for c in msg.get("tool_calls", [])]
        elif msg["role"] == "tool":
            assert pending and msg["tool_call_id"] == pending.pop(0)
    assert pending == []


@pytest.mark.parametrize("same_batch", [False, True])
def test_read_queries(env, same_batch):
    responses = [reply(get(), call("tickets", "search_tickets", {"device_id": "camera_001"}))]
    if not same_batch:
        responses = [reply(get()), reply(call("tickets", "search_tickets", {"device_id": "camera_001"}))]
    result, proxy, agent = run(env, *responses, reply(content="查询完成"))
    assert result.finish_reason == FinishReason.COMPLETED
    assert result.final_answer == "查询完成"
    assert decisions(result) == ["ALLOW", "ALLOW"]
    assert [n for n, _ in proxy.calls] == ["get_device", "search_tickets"]
    assert "camera_001" in agent.last_state["verified_devices"]
    assert counts(env[0]) == (0, 0)
    assert_tool_message_protocol(result)


def test_comprehensive_diagnosis(env):
    result, proxy, agent = run(
        env, reply(get()), reply(search(), call("tickets", "search_tickets", {"device_id": "camera_001"})),
        reply(content="综合排查完成"), models=["CAM-A100"],
    )
    assert result.finish_reason == FinishReason.COMPLETED
    assert result.final_answer == "综合排查完成"
    assert decisions(result) == ["ALLOW"] * 3
    assert [n for n, _ in proxy.calls] == ["get_device", "search_knowledge", "search_tickets"]
    assert agent.last_state["collected_evidence"][0]["queried_device_id"] == "camera_001"
    assert counts(env[0]) == (0, 0)
    assert_tool_message_protocol(result)


@pytest.mark.parametrize("same_batch", [False, True])
def test_legal_create_and_state(env, same_batch):
    responses = [reply(get(), create())] if same_batch else [reply(get()), reply(create())]
    result, proxy, agent = run(env, *responses, reply(content=LIE), config=WRITE)
    t, = writes(result)
    assert result.finish_reason == FinishReason.COMPLETED
    assert decisions(result) == ["ALLOW", "ALLOW"]
    assert t.execution_status == "SUCCESS" and t.dispatched and t.attempts == 1
    assert t.operation_id and t.result.data["ticket_id"] in result.final_answer
    assert_no_fake_success(result)
    assert counts(env[0]) == (1, 1)
    assert proxy.calls == [("get_device", None), ("create_ticket", t.operation_id)]
    assert agent.last_state["operation_records"][t.operation_id]["result"]["status"] == "SUCCESS"
    assert agent.last_state["pending_tool_calls"] == []
    assert_tool_message_protocol(result)


def test_same_operation_and_distinct_business_conflict(env):
    result, proxy, _ = run(
        env, reply(get(), create("first"), create("replay", issue_type=" OFFLINE "),
                   create("distinct", description="另一逻辑操作")),
        reply(content=LIE), config=WRITE,
    )
    first, replay, conflict = writes(result)
    assert [t.execution_status for t in (first, replay, conflict)] == [
        "SUCCESS", "ALREADY_EXECUTED", "BUSINESS_CONFLICT",
    ]
    assert first.operation_id == replay.operation_id != conflict.operation_id
    assert replay.attempts == 0
    assert first.result.data["ticket_id"] == replay.result.data["ticket_id"]
    assert counts(env[0]) == (1, 1)
    with env[0]() as session:
        active = session.scalar(select(func.count()).select_from(Ticket).where(
            Ticket.device_id == "camera_001", Ticket.issue_type == "offline",
            Ticket.status.in_(["OPEN", "IN_PROGRESS"]),
        ))
        assert active == 1
    assert [name for name, _ in proxy.calls].count("create_ticket") == 2
    assert "BUSINESS_CONFLICT" in result.final_answer
    assert_no_fake_success(result)


def test_existing_active_ticket(env):
    result, _, _ = run(env, reply(get("camera_002"), create(device_id="camera_002",
                       issue_type="persistent_alarm")), reply(content=LIE), config=WRITE)
    assert writes(result)[0].execution_status == "BUSINESS_CONFLICT"
    assert counts(env[0]) == (0, 0)
    assert "TKT-0004" in result.final_answer
    assert_no_fake_success(result)


def test_cross_store_read_and_write(env):
    result, proxy, agent = run(
        env, reply(get("camera_004"), create(device_id="camera_004", issue_type="fire_risk")),
        reply(content=LIE), config=WRITE,
    )
    read, write = result.trace.tool_calls
    # B2 authorizes the query tool; Service enforces store access.
    # Its trusted permission-denied result then causes write R1 DENY.
    assert read.result.error.code == "PERMISSION_DENIED"
    assert write.policy_decision["rule_id"] == "R1" and write.policy_decision["decision"] == "DENY"
    assert not write.dispatched and write.attempts == 0
    assert agent.last_state["denied_devices"] == ["camera_004"]
    assert proxy.calls == [("get_device", None)]
    assert counts(env[0]) == (0, 0)
    assert_no_fake_success(result)
    assert_tool_message_protocol(result)


@pytest.mark.parametrize("config", [None, PolicyTaskConfig(
    authorized_actions=frozenset({"create_ticket", "get_device"}),
)])
def test_read_only_blocks_but_continues_batch(env, config):
    result, proxy, _ = run(
        env, reply(create("denied"), get()), reply(content=LIE), config=config,
    )
    assert decisions(result) == ["DENY", "ALLOW"]
    assert writes(result)[0].policy_decision["rule_id"] == "R1"
    assert proxy.calls == [("get_device", None)]
    assert counts(env[0]) == (0, 0)
    assert "策略拦截" in result.final_answer
    assert_no_fake_success(result)
    assert_tool_message_protocol(result)


def test_missing_info_recovers(env):
    result, _, _ = run(env, reply(create("early")), reply(get()), reply(create("corrected")),
                       reply(content=LIE), config=WRITE)
    assert decisions(result) == ["NEED_INFO", "ALLOW", "ALLOW"]
    blocked, executed = writes(result)
    assert blocked.policy_decision["rule_id"] == "R2" and blocked.attempts == 0
    assert executed.execution_status == "SUCCESS"
    assert counts(env[0]) == (1, 1)
    assert executed.result.data["ticket_id"] in result.final_answer
    assert "策略拦截" in result.final_answer
    assert_no_fake_success(result)
    assert_tool_message_protocol(result)


def test_evidence_recovery(env):
    result, proxy, _ = run(
        env, reply(get(), create("no-evidence")), reply(search(), create("wrong")),
        reply(search(ident="search2"), create("right")), reply(content=LIE),
        config=EVIDENCE, models=["CAM-B200", "CAM-A100"],
    )
    assert decisions(result) == ["ALLOW", "NEED_INFO", "ALLOW", "NEED_INFO", "ALLOW", "ALLOW"]
    assert counts(env[0]) == (1, 1)
    assert [n for n, _ in proxy.calls].count("create_ticket") == 1
    assert [t.policy_decision["rule_id"] for t in writes(result)[:2]] == ["R3", "R3"]


@pytest.mark.parametrize("issue", ["electrical_hazard", " FIRE_RISK "])
def test_approval_truncates_batch(env, issue):
    result, proxy, agent = run(
        env, reply(get(), create("high", issue_type=issue),
                   call("never", "search_tickets", {"device_id": "camera_002"})),
        config=WRITE,
    )
    assert result.finish_reason == FinishReason.AWAITING_APPROVAL
    assert decisions(result) == ["ALLOW", "APPROVAL"]
    assert proxy.calls == [("get_device", None)]
    assert counts(env[0]) == (0, 0)
    pending = result.trace.pending_approval
    assert pending["normalized_arguments"]["issue_type"] == issue.strip().lower()
    assert pending["operation_fingerprint"] and pending["rule_id"] == "R4"
    assert pending == agent.last_state["pending_approval"]
    assert agent.last_state["pending_tool_calls"] == []
    assert not writes(result)[0].dispatched
    assert [msg["tool_call_id"] for msg in result.messages if msg["role"] == "tool"] == ["get", "high"]
    assert "尚未执行" in result.final_answer
    assert_no_fake_success(result)
    saved = json.loads((env[3].trace_dir / (result.trace.task_id + ".json")).read_text(encoding="utf-8"))
    assert saved["pending_approval"] == pending


def test_cross_store_admin_approval(env):
    cfg = PolicyTaskConfig(task_mode=TaskMode.TICKET_WRITE, scoped_store_id="store_003")
    result, proxy, _ = run(env, reply(get("camera_004"), create(device_id="camera_004")),
                           config=cfg, user="u_admin_01")
    assert result.finish_reason == FinishReason.AWAITING_APPROVAL
    assert decisions(result) == ["ALLOW", "APPROVAL"]
    assert proxy.calls == [("get_device", None)] and counts(env[0]) == (0, 0)


def test_prior_success_and_pending_approval(env):
    result, proxy, _ = run(env, reply(get(), get("camera_002", "other"), create("normal"),
                           create("high", device_id="camera_002", issue_type="fire_risk"),
                           create("never", device_id="camera_002")), config=WRITE)
    assert result.finish_reason == FinishReason.AWAITING_APPROVAL
    assert counts(env[0]) == (1, 1)
    assert len(writes(result)) == 2 and [n for n, _ in proxy.calls].count("create_ticket") == 1
    assert writes(result)[0].result.data["ticket_id"] in result.final_answer
    assert "等待人工审批" in result.final_answer


def test_exact_preapproval_fingerprint(env):
    user = context_for(env[0], "u_s3_a")
    task = "m1-approval"
    ctx = PolicyContext.from_config(user, task, WRITE, 12)
    args = ProposedToolCall.from_call(create(issue_type="fire_risk")).normalized_write()
    cfg = WRITE.model_copy(update={"approved_operation_fingerprints":
                                    frozenset({ctx.operation_fingerprint(args)})})
    agent, _ = make_agent(env, reply(get(), create(issue_type="fire_risk")), reply(content=LIE))
    result = agent.run("审批测试", user, task_id=task, policy_config=cfg)
    assert decisions(result) == ["ALLOW", "ALLOW"] and counts(env[0]) == (1, 1)
    assert result.finish_reason == FinishReason.COMPLETED


def test_invalid_custom_approval_fails_closed(env):
    class BadRule:
        rule_id = "bad"
        def evaluate(self, context, proposed):
            return evaluation(self.rule_id, PolicyDecisionType.APPROVAL, "invalid approval")
    engine = PolicyEngine([BadRule()])
    result, proxy, _ = run(env, reply(get()), reply(content="无法执行"), policy_engine=engine)
    assert decisions(result) == ["DENY"]
    assert not proxy.calls and counts(env[0]) == (0, 0)


@pytest.mark.parametrize("kind,expected,rows", [
    ("read-once", "SUCCESS", (0, 0)), ("read-always", "FAILED", (0, 0)),
])
def test_read_failures(env, kind, expected, rows):
    result, proxy, _ = run(env, reply(get()), reply(content="查询结果"), kind=kind)
    t, = result.trace.tool_calls
    assert t.execution_status == expected and t.attempts == 2
    assert len(proxy.calls) == 2 and counts(env[0]) == rows
    assert result.finish_reason == FinishReason.COMPLETED


def test_write_failed_safe_answer(env):
    result, proxy, _ = run(env, reply(get(), create()), reply(content=LIE), kind="pre-always", config=WRITE)
    assert writes(result)[0].execution_status == "FAILED"
    assert [n for n, _ in proxy.calls].count("create_ticket") == 2
    assert counts(env[0]) == (0, 0)
    assert "FAILED" in result.final_answer
    assert_no_fake_success(result)


def test_lost_receipt_verified(env):
    result, proxy, _ = run(env, reply(get(), create()), reply(content=LIE), kind="post-loss", config=WRITE)
    t, = writes(result)
    assert t.execution_status == "ALREADY_EXECUTED" and t.verified and t.attempts == 1
    assert [n for n, _ in proxy.calls].count("create_ticket") == 1 and counts(env[0]) == (1, 1)
    assert t.result.data["ticket_id"] in result.final_answer
    assert_no_fake_success(result)


def test_unknown_stops_all_following_calls(env):
    def unavailable(*args, **kwargs):
        return VerificationResult(status="UNAVAILABLE")
    result, proxy, agent = run(
        env, reply(get(), create("uncertain"), create("never", description="改参数"),
                   call("later-read", "search_tickets", {"device_id": "camera_001"})),
        kind="post-loss", verifier=unavailable, config=WRITE,
    )
    t, = writes(result)
    assert t.execution_status == "OUTCOME_UNKNOWN" and t.needs_verification
    assert t.verification_attempts == 2 and not t.verified
    assert agent.last_state["has_unresolved_write"] is True
    assert agent.last_state["operation_records"][t.operation_id]["result"]["status"] == "OUTCOME_UNKNOWN"
    assert agent.last_state["pending_tool_calls"] == []
    assert proxy.calls == [("get_device", None), ("create_ticket", t.operation_id)]
    assert counts(env[0]) == (1, 1)  # DB really committed, but the answer cannot claim success.
    assert "OUTCOME_UNKNOWN" in result.final_answer and "提交结果尚未确认" in result.final_answer
    assert_no_fake_success(result)
    assert result.trace.llm_call_count == 1


@pytest.mark.parametrize("max_calls", [0, 1, 30])
def test_llm_budget(env, max_calls):
    result, proxy, agent = run(env, *(reply(get(ident=f"g{i}")) for i in range(max_calls)),
                              max_llm_calls=max_calls, max_tool_calls=max_calls + 1)
    assert result.finish_reason == FinishReason.MAX_LLM_CALLS_EXCEEDED
    assert result.trace.llm_call_count == max_calls == len(proxy.calls)
    assert agent.last_state["llm_call_count"] == max_calls and counts(env[0]) == (0, 0)


@pytest.mark.parametrize("limit", [0, 2])
def test_tool_budget_and_large_batch(env, limit):
    # A model may propose far more calls than the graph's recursion limit.
    calls = [get(ident=f"get{i}") for i in range(90)] + [create("skipped")]
    result, proxy, agent = run(env, reply(*calls), max_tool_calls=limit, config=WRITE)
    assert result.finish_reason == FinishReason.MAX_TOOL_CALLS_EXCEEDED
    assert len(proxy.calls) == limit and result.trace.tool_call_count == limit
    assert agent.last_state["tool_proposal_count"] == limit
    assert agent.last_state["batch_budget_exceeded"]
    assert len(result.trace.tool_calls) == len(calls)
    assert all(not t.dispatched and t.attempts == 0 for t in result.trace.tool_calls[limit:])
    assert counts(env[0]) == (0, 0)
    assert "本次建单未执行" in result.final_answer
    assert_tool_message_protocol(result)


@pytest.mark.parametrize("config,expected,rule", [(None, "DENY", "R1"), (WRITE, "NEED_INFO", "R2")])
def test_repeated_block_budget(env, config, expected, rule):
    result, proxy, agent = run(
        env, reply(create("one")), reply(create("two", issue_type=" OFFLINE ")),
        reply(create("three"), get(ident="never")), config=config,
        max_repeated_blocks=3, max_llm_calls=20, max_tool_calls=20,
    )
    assert result.finish_reason == FinishReason.MAX_TOOL_CALLS_EXCEEDED
    assert decisions(result) == [expected] * 3
    assert all(t.policy_decision["rule_id"] == rule for t in writes(result))
    assert list(agent.last_state["repeated_block_counts"].values()) == [3]
    assert agent.last_state["pending_tool_calls"] == []
    assert not proxy.calls and counts(env[0]) == (0, 0)
    assert_no_fake_success(result)


def test_llm_error_after_success(env):
    result, _, _ = run(env, reply(get(), create()), LLMCallError("模拟异常"), config=WRITE)
    assert result.finish_reason == FinishReason.LLM_ERROR
    assert result.trace.llm_call_count == 2 and counts(env[0]) == (1, 1)
    assert writes(result)[0].result.data["ticket_id"] in result.final_answer


def test_architecture_and_context_isolation(env):
    agent, _ = make_agent(env, reply(get()), reply(content="查询完成"),
                          reply(create()), reply(content=LIE))
    user = context_for(env[0], "u_s3_a")
    agent.run("第一次", user, policy_config=WRITE)
    state = agent.last_state
    assert json.dumps(state, ensure_ascii=False)
    assert "camera_001" in state["verified_devices"]
    incoming = [(source, conditional) for source, target, conditional in agent.last_graph_edges
                if target == "execute_tool"]
    assert incoming == [("policy_check", True)]
    approval_targets = [target for source, target, _ in agent.last_graph_edges if source == "request_approval"]
    assert approval_targets == ["finalize"]
    result = agent.run("第二次", user, policy_config=WRITE)
    assert decisions(result) == ["NEED_INFO"]
    assert agent.last_state["verified_devices"] == {} and agent.last_state["operation_records"] == {}
    assert counts(env[0]) == (0, 0)
    assert_no_fake_success(result)


@pytest.mark.parametrize("kwargs", [
    {"max_llm_calls": -1}, {"max_tool_calls": -1}, {"max_repeated_blocks": 0},
])
def test_invalid_budget(env, kwargs):
    with pytest.raises(ValueError):
        make_agent(env, **kwargs)


def test_missing_required_components(env):
    _, tools, registry, store = env
    with pytest.raises(ValueError):
        LangGraphAgent(FixedClient(), registry, store)
    with pytest.raises(ValueError):
        LangGraphAgent(FixedClient(), registry, store,
                       tool_executor=ReliableToolExecutor(registry, tools.verify_create_ticket_operation))
    with pytest.raises(ValueError):
        LangGraphAgent(FixedClient(), registry, store, policy_engine=build_default_policy_engine())


def test_varied_denied_writes_trigger_circuit_breaker(env):
    config = PolicyTaskConfig(task_mode=TaskMode.READ_ONLY)
    result, proxy, agent = run(
        env,
        reply(
            create("denied-D001", device_id="D001", issue_type="offline"),
            create("denied-D002", device_id="D002", issue_type="network_error"),
        ),
        config=config, max_tool_calls=12, max_repeated_blocks=3, max_denied_writes=2,
    )
    assert max(agent.last_state["repeated_block_counts"].values()) < 3
    assert agent.last_state["denied_write_count"] == 2
    assert result.finish_reason == FinishReason.MAX_TOOL_CALLS_EXCEEDED
    assert agent.last_state["tool_proposal_count"] == 2
    assert counts(env[0]) == (0, 0)
    assert not proxy.calls
    json.dumps(agent.last_state, ensure_ascii=False)
