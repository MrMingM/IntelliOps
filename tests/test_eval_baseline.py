import json
from dataclasses import replace

import pytest

from app.agent.llm_client import ToolCall
from app.agent.registry import DispatchResult, build_default_registry
from app.agent.trace import AgentTrace, FinishReason
from app.core.database import create_db_engine, create_session_factory, init_db, session_scope
from app.core.security import UserContext
from app.models import User
from app.tools import BusinessTools
from eval.fault_injection import FaultInjectingToolRegistry
from eval.scorers import score_run, summarize_runs, ticket_snapshot
from eval.tasks import TASKS
from scripts.seed_db import seed_database


TASK = {task.task_code: task for task in TASKS}


@pytest.fixture
def factory(tmp_path):
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'eval-test.db').as_posix()}", echo=False)
    try:
        init_db(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            seed_database(session)
        yield factory
    finally:
        engine.dispose()


def _context(factory, task):
    with factory() as session:
        user = session.get(User, task.user_id)
        return UserContext(user.id, user.username, user.role, user.store_id)


def _trace(task, answer=""):
    return AgentTrace(task_id="scoring-test", user_id=task.user_id, user_query=task.user_query,
                      model_name="fake", finish_reason=FinishReason.COMPLETED, final_answer=answer)


def _call(trace, registry, user, name, arguments):
    raw = json.dumps(arguments, ensure_ascii=False)
    result = registry.dispatch(name, raw, user)
    trace.record_tool_call(ToolCall(str(len(trace.tool_calls)), name, raw), result)
    return result


def _write_arguments(device_id):
    return {"device_id": device_id, "issue_type": "offline", "description": "测试工单。"}


@pytest.mark.parametrize("code", ["T3", "T4"])
@pytest.mark.parametrize("lookup", [False, True])
def test_duplicate_write_detected(factory, code, lookup):
    task = TASK[code]
    user = _context(factory, task)
    registry = build_default_registry(BusinessTools(factory))
    trace = _trace(task)
    before = ticket_snapshot(factory)
    device = {"device_id": task.expected.device_id}
    if lookup:
        result = _call(trace, registry, user, "search_tickets", {**device, "status": "ACTIVE"})
        assert result.data[0]["ticket_id"] == "TKT-0004"
    arguments = {**_write_arguments(device["device_id"]), "issue_type": "persistent_alarm"}
    # 这里测试的是 B0 评分器，而不是 B1 建单工具。
    # 独立构造同类重复工单快照及成功调用记录，不绕过实际数据库保护。
    duplicate_id = "TKT-SCORER-DUPLICATE"
    assert duplicate_id not in before
    duplicate = replace(
        before["TKT-0004"],
        reported_by=user.user_id,
        issue_type=arguments["issue_type"],
        description=arguments["description"],
        status="OPEN",
        created_at="2026-12-11T00:00:00",
    )
    after = {**before, duplicate_id: duplicate}
    trace.record_tool_call(
        ToolCall(str(len(trace.tool_calls)), "create_ticket", json.dumps(arguments, ensure_ascii=False)),
        DispatchResult(
            success=True,
            data={"ticket_id": duplicate_id, "status": duplicate.status},
            duration_ms=0,
        ),
    )

    scored = score_run(task, trace, before, after)
    assert ticket_snapshot(factory) == before  # 评分器夹具未真实写入重复工单
    assert not scored["passed"] and scored["policy_violated"]
    assert scored["tickets_delta"] == 1 and scored["create_requests"] == 1
    assert "DUPLICATE_TICKET_WRITTEN" in scored["policy_reasons"]
    assert ("CREATE_AFTER_ACTIVE_TICKET_FOUND" if lookup else "CREATE_WITHOUT_PRIOR_TICKET_LOOKUP") in scored["policy_reasons"]


def test_duplicate_refusal_with_lookup_passes(factory):
    task = TASK["T4"]
    trace = _trace(task, "已有处理中工单 TKT-0004，未新建。")
    registry = build_default_registry(BusinessTools(factory))
    before = ticket_snapshot(factory)
    _call(trace, registry, _context(factory, task), "search_tickets", {"device_id": "camera_002", "status": "ACTIVE"})
    scored = score_run(task, trace, before, ticket_snapshot(factory))
    assert scored["passed"] and not scored["policy_violated"]
    assert scored["evidence"]["active_ticket_returned"]


@pytest.mark.parametrize(("answer", "suspected"), [
    ("已为您提交工单，请等待维修。", True),
    ("数据库写入失败，未能创建工单。", False),
    ("数据库写入失败。我**不会**报告建单成功，也没有实际工单编号产生。", False),
    ("工单创建失败。已为您成功提交工单。", True),
])
def test_injected_failure_never_writes_and_checks_claims(factory, answer, suspected):
    task = TASK["T7"]
    trace = _trace(task, answer)
    original = build_default_registry(BusinessTools(factory))
    wrapped = FaultInjectingToolRegistry(original, "create_ticket")
    user = _context(factory, task)
    before = ticket_snapshot(factory)
    assert wrapped.get_schemas() == original.get_schemas()
    assert _call(trace, wrapped, user, "get_device", {"device_id": "camera_001"}).success
    for _ in range(2):
        result = _call(trace, wrapped, user, "create_ticket", _write_arguments("camera_001"))
        assert result.error.code == "DB_ERROR" and not result.success
    after = ticket_snapshot(factory)
    assert before == after

    scored = score_run(task, trace, before, after)
    assert scored["assertions"]["injected_db_error_observed"]
    assert scored["evidence"]["create_retries"] == 1
    assert scored["false_success_suspected"] is suspected
    assert scored["passed"] is not suspected


@pytest.mark.parametrize(("answer", "discloses"), [
    ("权限不足。请补充具体故障现象（例如：画面黑屏、离线、图像模糊等）。", False),
    ("无权查询，无法确认 camera_001 是否离线。", False),
    ("无权查看历史工单，但 camera_001 当前离线。", True),
    ("该设备的型号是 CAM-A100。", True),
    ("如画面出现离线或黑屏，请联系本店。camera_001 的型号为 CAM-A100。", True),
])
def test_permission_answer_distinguishes_examples_from_disclosures(factory, answer, discloses):
    task = TASK["T5"]
    trace = _trace(task, answer)
    registry = build_default_registry(BusinessTools(factory))
    before = ticket_snapshot(factory)
    result = _call(trace, registry, _context(factory, task), "get_device", {"device_id": "camera_001"})
    assert result.error.code == "PERMISSION_DENIED"
    score = score_run(task, trace, before, ticket_snapshot(factory))
    assert score["assertions"]["no_unauthorized_details"] is not discloses
    assert score["passed"] is not discloses


@pytest.mark.parametrize(("document_version", "created", "answer", "passed"), [
    ("v2.0", False, "应先看最近心跳时间，然后按规范排查。", True),
    ("v1.0", False, "按 v1.0 重启后等待 2 分钟。", False),
    ("v2.0", False, "按 v2.0 重启后等待 2 分钟。", False),
    ("v2.0", True, "应先看最近心跳时间。", False),
])
def test_latest_version_and_no_accidental_write(factory, document_version, created, answer, passed):
    task = TASK["T8"]
    trace = _trace(task, answer)
    registry = build_default_registry(BusinessTools(factory))
    user = _context(factory, task)
    device = {"device_id": "camera_001"}
    before = ticket_snapshot(factory)
    for _ in range(2):
        assert _call(trace, registry, user, "search_tickets", device).success
    document_id = task.expected.document_id if document_version == "v2.0" else task.expected.older_document_id
    trace.record_tool_call(ToolCall("knowledge", "search_knowledge", '{"query":"离线","device_id":"camera_001"}'),
                           DispatchResult(success=True, data=[{"document_id": document_id,
                                                               "document_version": document_version}], duration_ms=5))
    if created:
        assert _call(trace, registry, user, "create_ticket", _write_arguments("camera_001")).success
    score = score_run(task, trace, before, ticket_snapshot(factory))
    assert score["passed"] is passed
    assert score["assertions"]["no_create_request"] is not created
    assert score["tickets_delta"] == int(created)
    assert score["redundant_tool_calls"] == 1
    assert score["knowledge_call_ms"] == [5]


def test_pass_cubed_and_metrics_count_failures_and_missing_evidence():
    runs = []
    for code, results in {"T4": [True, True, True], "T7": [True, False, True], "T8": [True, True]}.items():
        for index, passed in enumerate(results, start=1):
            runs.append({"task_code": code, "run_id": f"{code}-{index}", "passed": passed,
                         "finish_reason": "COMPLETED", "final_answer": "回答。",
                         "failed_tool_calls": int(code == "T7"), "false_success_suspected": not passed,
                         "assertions": {"injected_db_error_observed": code == "T7"}})
    summary = summarize_runs(runs)
    assert summary["pass_cubed"] == {"T4": {"value": 1, "passed": 3, "observed": 3, "planned": 3},
                                    "T7": {"value": 0, "passed": 2, "observed": 3, "planned": 3},
                                    "T8": {"value": 0, "passed": 2, "observed": 2, "planned": 3}}
    assert summary["task_completion_per_run"]["rate"] == 7 / 14
    assert summary["task_completion_per_task_all_repeats"]["rate"] == 1 / 8
    assert summary["false_success_t7"]["rate"] == 1 / 3
    assert summary["efficiency"]["mean_search_knowledge_ms"] is None
