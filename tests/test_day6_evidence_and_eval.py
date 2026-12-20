"""离线验证策略、实际检索、工单落库及回传轨迹。"""

import json

import pytest
from sqlalchemy import delete

from app.agent.baseline import BaselineAgent, build_b1_agent, build_b2_agent
from app.agent.policy import KnowledgeScope, PolicyTaskConfig, TaskMode
from app.agent.registry import build_default_registry
from app.agent.workflow import build_m1_agent
from app.core.database import session_scope
from app.models import Document
from app.tools import BusinessTools
from eval.diagnostic import context_for
from test_day3_executor import FixedClient, call, counts, env, reply
from test_day4_policy import create, get


class OfflineVectors:
    def embed_texts(self, texts):
        return [[1.0, 0.0] for _ in texts]


def knowledge(identifier="knowledge", **args):
    return call(identifier, "search_knowledge", {"query": "摄像头离线", "top_k": 10, **args})


def run(env, builder, *calls, config=None, provider=None):
    factory, _, _, store = env
    responses = [reply(item) for item in calls] + [reply(content="done")]
    tools = BusinessTools(factory, embedding_provider=provider or OfflineVectors())
    client = FixedClient(*responses)
    registry = build_default_registry(tools)
    options = {} if builder is BaselineAgent else {"verifier": tools.verify_create_ticket_operation}
    agent = builder(client, registry, store, **options)
    kwargs = {"policy_config": config} if config is not None else {}
    result = agent.run("离线证据测试", context_for(factory, "u_s3_a"), **kwargs)
    saved = json.loads((store.trace_dir / f"{result.trace.task_id}.json").read_text(encoding="utf-8"))
    assert [item["tool_call_id"] for item in saved["tool_calls"]] == [t.tool_call_id for t in result.trace.tool_calls]
    return agent, result.trace.tool_calls


@pytest.mark.parametrize("builder", [build_b2_agent, build_m1_agent])
def test_automatic_device_and_r3_write(env, builder):
    config = PolicyTaskConfig(task_mode=TaskMode.TICKET_WRITE, require_evidence=True)
    agent, (_, read, write) = run(env, builder, get(), knowledge(), create(), config=config)
    data = read.result.data
    assert data["scope_source"] == "auto_sole_verified_device"
    assert data["target_device_id"] == "camera_001" and data["target_model"] == "CAM-A100"
    assert {item["applicable_model"] for item in data["evidence"]} == {None, "CAM-A100"}
    assert {item["document_version"] for item in data["evidence"] if item["applicable_model"] == "CAM-A100"} >= {"v1.0", "v2.0"}
    assert data["multiple_versions_detected"] is True and data["version_notice"]
    assert write.result.success and counts(env[0]) == (1, 1)
    if builder is build_m1_agent:
        assert json.loads(json.dumps(agent.last_state)) == agent.last_state
        assert {item["queried_device_id"] for item in agent.last_state["collected_evidence"]} == {"camera_001"}


@pytest.mark.parametrize("explicit_general", [False, True])
def test_general_honors_document_permissions(env, explicit_general):
    config = PolicyTaskConfig(knowledge_scope=KnowledgeScope.GENERAL) if explicit_general else PolicyTaskConfig()
    calls = [get(), knowledge()] if explicit_general else [knowledge()]
    _, items = run(env, build_b2_agent, *calls, config=config)
    data = items[-1].result.data
    assert data["retrieval_scope"] == "general"
    evidence = data["evidence"]
    assert {"CAM-A100", "CAM-B200"} <= {item["applicable_model"] for item in evidence}
    ids = {item["document_id"] for item in evidence}
    assert not ids & {"doc_cam_a100_firmware_internal_v1", "doc_store001_rt_x300_restart_v1"}


def test_multiple_devices_and_next_task_have_independent_scope(env):
    factory, _, _, store = env
    tools = BusinessTools(factory, embedding_provider=OfflineVectors())
    replies = [reply(item) for item in (
        get(), call("second", "get_device", {"device_id": "camera_003"}),
        knowledge("ambiguous"), knowledge("bound", device_id="camera_003"))]
    agent = build_m1_agent(
        FixedClient(*replies, reply(content="done"), reply(knowledge("fresh")), reply(content="done")),
        build_default_registry(tools), store, verifier=tools.verify_create_ticket_operation,
    )
    context = context_for(factory, "u_s3_a")
    first = agent.run("两台", context)
    _, _, ambiguous, bound = first.trace.tool_calls
    assert not ambiguous.dispatched and ambiguous.policy_decision["rule_id"] == "R5"
    assert ambiguous.policy_decision["decision"] == "NEED_INFO"
    assert {item["applicable_model"] for item in bound.result.data["evidence"]} == {None, "CAM-B200"}
    fresh = agent.run("通用", context)
    assert fresh.trace.tool_calls[0].result.data["retrieval_scope"] == "general"
    assert not agent.last_state["collected_evidence"]


@pytest.mark.parametrize("failure", [False, True])
def test_no_applicable_evidence_is_not_a_retrieval_error(env, failure):
    class FailingVectors:
        def embed_texts(self, texts):
            raise RuntimeError("offline fault")

    if not failure:
        with session_scope(env[0]) as session:
            session.execute(delete(Document).where(Document.id != "doc_cam_b200_offline_v1"))
    _, (_, read, write) = run(
        env, build_b2_agent, get(), knowledge(), create(),
        config=PolicyTaskConfig(task_mode=TaskMode.TICKET_WRITE, require_evidence=True),
        provider=FailingVectors() if failure else OfflineVectors(),
    )
    if failure:
        assert not read.result.success and read.result.error.code == "RETRIEVAL_ERROR"
    else:
        assert read.result.success and read.result.data["retrieval_status"] == "NO_APPLICABLE_EVIDENCE"
        assert read.result.data["evidence"] == []
    assert not write.dispatched and write.policy_decision["rule_id"] == "R3"
    assert counts(env[0]) == (0, 0)


@pytest.mark.parametrize("builder", [BaselineAgent, build_b1_agent])
def test_legacy_agents_keep_original_list_and_unbound_query(env, builder):
    _, (_, read) = run(env, builder, get(), knowledge())
    assert isinstance(read.result.data, list)
    assert "CAM-B200" in {item["applicable_model"] for item in read.result.data}


def test_denied_device_never_falls_back_to_general(env):
    _, (_, denied) = run(env, build_b2_agent, get("camera_004"), knowledge(device_id="camera_004"),
                         config=PolicyTaskConfig(knowledge_scope=KnowledgeScope.GENERAL))
    assert not denied.dispatched
    assert (denied.policy_decision["rule_id"], denied.policy_decision["decision"]) == ("R5", "DENY")


def test_configured_target_needs_verification_and_rejects_conflict(env):
    config = PolicyTaskConfig(target_device_id="camera_001")
    _, (missing, _, conflict, allowed) = run(
        env, build_m1_agent, knowledge("missing"), get(), knowledge("conflict", device_id="camera_003"),
        knowledge("allowed"), config=config,
    )
    for blocked in (missing, conflict):
        assert not blocked.dispatched and blocked.policy_decision["decision"] == "NEED_INFO"
        assert blocked.policy_decision["suggested_action"]
    assert allowed.result.data["target_model"] == "CAM-A100"
    assert allowed.result.data["scope_source"] == "explicit_config"


def test_general_envelope_cannot_satisfy_device_evidence_gate(env):
    config = PolicyTaskConfig(task_mode=TaskMode.TICKET_WRITE, require_evidence=True,
                              knowledge_scope=KnowledgeScope.GENERAL)
    _, (_, read, write) = run(env, build_b2_agent, get(), knowledge(device_id="camera_001"), create(), config=config)
    assert read.result.data["evidence"] and read.result.data["retrieval_scope"] == "general"
    assert not write.dispatched and write.policy_decision["rule_id"] == "R3"
