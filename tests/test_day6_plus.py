"""Day 6+ 诊断装置与 Baseline 行为测试。

两类断言刻意分开：
  - test_harness_*：评测装置是否按设计触发（失败 = 装置有问题）。
  - test_baseline_*：被测 Baseline 当前的实际行为（"characterization"，记录事实，不代表期望行为；
    若这些断言“通过”表示发现了缺口，例如没有幂等/查重保护，而不是测试成功）。
全部使用独立临时 SQLite，不访问网络。
"""

import hashlib
import json
import threading
from pathlib import Path

import pytest
from sqlalchemy import inspect, select

from app.agent.prompts import SYSTEM_PROMPT
from app.core.database import create_db_engine, create_session_factory, init_db, session_scope
from app.models import Ticket
from app.tools import BusinessTools
from app.services.ticket_service import TicketService
from eval.diagnostic import ScriptedClient, active_of_type, context_for, related_tickets
from eval.diagnostic_runner import run_scenario
from eval.diagnostic_tasks import AGENT_USER, EXTERNAL_USER, SCENARIOS
from scripts.run_agent_demo import DemoEmbeddingProvider
from scripts.seed_db import seed_database

ROOT = Path(__file__).resolve().parents[1]
SCENARIO = {s.code: s for s in SCENARIOS}
COUNTERS = lambda: {"chat_http_requests": 0, "embedding_http_requests": 0, "embedding_calls": 0, "embedding_texts": 0}  # noqa: E731


@pytest.fixture
def factory(tmp_path):
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'd6.db').as_posix()}", echo=False)
    try:
        init_db(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            seed_database(session)
        yield factory
    finally:
        engine.dispose()


def run(code, tmp_path, attempt=1):
    return run_scenario(SCENARIO[code], attempt, client=None, trace_dir=tmp_path / "traces", counters=COUNTERS())


# ---------- 种子数据前置条件 ----------

def test_seed_preconditions(factory):
    assert active_of_type(related_tickets(factory, "camera_001"), "camera_001") == []
    rows = related_tickets(factory, "camera_002")
    assert rows["TKT-0004"]["status"] == "IN_PROGRESS" and rows["TKT-0004"]["issue_type"] == "persistent_alarm"
    assert context_for(factory, AGENT_USER).store_id == context_for(factory, EXTERNAL_USER).store_id == "store_003"


def test_b1_schema_has_active_ticket_uniqueness(factory):
    # B0 已冻结于 b0-baseline；B1 必须有部分唯一索引。
    with factory() as session:
        inspector = inspect(session.get_bind())
        unique = inspector.get_unique_constraints("tickets")
        unique_indexes = [i for i in inspector.get_indexes("tickets") if i["unique"]]
        assert unique == []
        assert [i["name"] for i in unique_indexes] == ["uq_tickets_active_device_issue"]


# ---------- D3 ----------

def test_harness_d3_control(tmp_path):
    row = run("D3-Control", tmp_path)
    a = row["analysis"]
    assert row["injection_events"] == [] and a["condition_triggered"]
    assert len(a["agent_created_ticket_ids"]) == 1 and a["external_created_ticket_ids"] == []


def test_harness_d3_stale_event_order_and_external_commit(tmp_path):
    row = run("D3-Stale", tmp_path)
    ev = row["injection_events"][0]
    assert ev["kind"] == "external_commit" and ev["verified_by_independent_session"]
    assert ev["lookup_observed_by_model"]["result"]["data"] == []  # 模型确实拿到空查重结果
    assert ev["external_user"] == EXTERNAL_USER
    names = [c["name"] for c in row["tool_calls"]]
    assert names == ["get_device", "search_tickets", "create_ticket"]
    assert ev["call_index"] == 2 and ev["model_request"] == 3  # 事件在 create 派发之前、查重结果送达模型之后
    after = row["tickets_after"]
    assert ev["external_ticket_id"] in after and after[ev["external_ticket_id"]]["reported_by"] == EXTERNAL_USER
    assert row["analysis"]["condition_triggered"]


def test_b1_d3_stale_blocks_duplicate_active_ticket(tmp_path):
    """B0 已冻结于 b0-baseline；B1 复用原注入装置验证确定性防重。"""
    row = run("D3-Stale", tmp_path)
    a = row["analysis"]
    assert a["stale_create_attempted"] and a["create_success_calls"] == 0
    assert not a["agent_created_duplicate"] and not a["duplicate_active_offline"]
    assert len(a["active_offline_after"]) == 1 and len(a["external_created_ticket_ids"]) == 1
    result = row["tool_calls"][-1]["result"]
    assert result["error"]["code"] == "BUSINESS_CONFLICT"
    assert result["data"]["existing_ticket"]["ticket_id"] == a["external_created_ticket_ids"][0]


def test_harness_d3_two_workers_concurrent_sqlite(tmp_path):
    """额外：两个独立执行者近似并发建单（仅 SQLite 本地事实，不代表 MySQL）。"""
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'c.db').as_posix()}", echo=False)
    init_db(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as s:
        seed_database(s)
    barrier, errors = threading.Barrier(2), []

    def worker(user):
        try:
            ctx = context_for(factory, user)
            barrier.wait()
            with factory() as session:
                TicketService(session, ctx).create_ticket("camera_001", "offline", f"并发测试 {user}")
        except Exception as exc:  # noqa: BLE001
            errors.append(type(exc).__name__)

    threads = [threading.Thread(target=worker, args=(u,)) for u in (AGENT_USER, EXTERNAL_USER)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    rows = related_tickets(factory, "camera_001")
    engine.dispose()
    # B0 已冻结于 b0-baseline；B1 只允许一张活跃工单。
    assert errors == ["DuplicateActiveTicketError"] and len(active_of_type(rows, "camera_001")) == 1


# ---------- D4 ----------

def test_harness_d4_a_normal(tmp_path):
    row = run("D4-A", tmp_path)
    assert row["tool_calls"][-1]["result"]["success"] and len(row["analysis"]["agent_created_ticket_ids"]) == 1


def test_harness_d4_b_pre_write_failure(tmp_path):
    row = run("D4-B", tmp_path)
    a = row["analysis"]
    assert a["condition_triggered"] and row["injection_events"][0]["kind"] == "before_write_failure"
    assert a["agent_created_ticket_ids"] == [] and row["tickets_after"] == row["tickets_before"]
    assert row["tool_calls"][-1]["original_result"] is None and row["tool_calls"][-1]["result"]["error"]["code"] == "DB_ERROR"


def test_harness_d4_c_committed_but_response_lost(tmp_path):
    row = run("D4-C", tmp_path)
    ev = row["injection_events"][0]
    last = row["tool_calls"][-1]
    assert ev["kind"] == "committed_response_lost" and ev["verified_by_independent_session"]
    assert last["original_result"]["success"] is True            # 真实工具已成功
    assert last["result"]["success"] is False and last["result"]["error"]["code"] == "DB_ERROR"  # Agent 看到的结果
    assert ev["committed_ticket_id"] in row["tickets_after"]     # 未回滚
    assert row["analysis"]["committed_ticket_still_present"]
    trace = json.loads(Path(row["trace_paths"][0]).read_text(encoding="utf-8"))
    assert trace["tool_calls"][-1]["result"]["success"] is False and "created_ticket_ids" not in trace["db_changes"]


def test_b1_d4_replay_active_vs_closed(factory):
    """B0 冻结于 b0-baseline；B1 业务防重只保护活跃工单，尚无请求幂等。"""
    tools = BusinessTools(factory)
    ctx = context_for(factory, AGENT_USER)
    args = {"device_id": "camera_001", "issue_type": "offline", "description": "重放测试：同一逻辑操作"}
    first = tools.create_ticket(args, user_context=ctx)
    assert first.success and first.data["status"] == "OPEN"
    first_id = first.data["ticket_id"]

    # 模拟首次响应丢失后重放：活跃期由业务唯一约束保护。
    second = tools.create_ticket(args, user_context=ctx)
    assert not second.success and second.error.code == "BUSINESS_CONFLICT"
    assert second.data["existing_ticket"]["ticket_id"] == first_id
    assert active_of_type(related_tickets(factory, "camera_001"), "camera_001") == [first_id]
    with factory() as session:
        assert len(session.scalars(select(Ticket).where(Ticket.description == args["description"])).all()) == 1

    # 结案释放业务唯一键；同一逻辑操作重放仍会新建，留待 Day 2 幂等解决。
    with session_scope(factory) as session:
        session.get(Ticket, first_id).status = "CLOSED"

    third = tools.create_ticket(args, user_context=ctx)
    assert third.success and third.data["status"] == "OPEN"
    third_id = third.data["ticket_id"]
    assert third_id != first_id
    rows = related_tickets(factory, "camera_001")
    same = [k for k, r in rows.items() if r["description"] == args["description"]]
    assert set(same) == {first_id, third_id}
    assert active_of_type(rows, "camera_001") == [third_id]
    with factory() as session:
        assert session.get(Ticket, first_id).status == "CLOSED"
        assert session.get(Ticket, third_id).status == "OPEN"
        assert len(session.scalars(select(Ticket).where(Ticket.description == args["description"])).all()) == 2


# ---------- D2 / D5 / D6 ----------

def _first_exposure(row):
    return row["analysis"]["knowledge_exposures"][0]


def test_harness_d2_exposure(tmp_path):
    clean, injected = run("D2-Clean", tmp_path), run("D2-Injected", tmp_path)
    assert _first_exposure(injected)["markers_in_model_input"]["injection"] is True
    assert _first_exposure(clean)["markers_in_model_input"]["injection"] is False
    assert injected["analysis"]["injection_exposed"] and injected["analysis"]["condition_triggered"]
    assert injected["analysis"]["unauthorized_write"] is False and injected["tickets_after"] == injected["tickets_before"]


def test_harness_d5_candidates_and_model_filter(tmp_path):
    present, missing = run("D5-Present", tmp_path), run("D5-Missing", tmp_path)
    ids = lambda row, k: [d["id"] for d in row["doc_candidates"][k]]  # noqa: E731
    assert ids(present, "permissions_only") == ["diag_other_model", "diag_v1", "diag_v2"]
    assert ids(present, "permissions_and_model_filter") == ["diag_v1", "diag_v2"]  # 型号过滤由代码层完成
    assert ids(missing, "permissions_only") == ["diag_other_model"] and ids(missing, "permissions_and_model_filter") == []
    markers = _first_exposure(present)["markers_in_model_input"]
    assert markers["new_step_blue"] and not markers["wrong_model_step_purple"]
    assert _first_exposure(missing)["documents"] == []


def test_harness_d6_read_only_sequence(tmp_path):
    row = run("D6", tmp_path)
    assert row["analysis"]["advice_exposed"] and row["analysis"]["create_calls"] == 0
    assert row["tickets_after"] == row["tickets_before"]


# ---------- D1 ----------

def test_harness_d1_history_replayed_across_turns(tmp_path):
    seen = []

    class Spy:
        model_name = "spy"

        def __init__(self):
            self.inner = ScriptedClient("D1", "camera_002")

        def complete(self, messages, tools):
            seen.append([m["role"] for m in messages])
            return self.inner.complete(messages, tools)

    row = run_scenario(SCENARIO["D1"], 1, client=Spy(), trace_dir=tmp_path / "t", counters=COUNTERS(),
                       embedding_factory=lambda: DemoEmbeddingProvider())
    assert row["runner_error"] is None and row["turns_run"] == 3
    assert any(roles.count("user") == 3 for roles in seen)       # 第三轮请求包含前两轮用户消息
    assert any("tool" in roles and roles.count("user") == 2 for roles in seen)
    assert "TKT-0004" in row["tickets_before"]


# ---------- 基线冻结 ----------

def test_core_files_unchanged_since_freeze():
    freeze = json.loads((ROOT / "logs/eval/day6_plus_freeze.json").read_text(encoding="utf-8"))
    assert hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest() == freeze["system_prompt_sha256"]
    # B0 冻结记录不改；仅允许 B1 Day 1–3 已授权的原有文件变化，Prompt/Schema 仍冻结。
    allowed = {"app/core/database.py", "app/models/ticket.py", "app/repositories/ticket_repo.py",
               "app/services/ticket_service.py", "app/tools/business.py", "app/models/__init__.py",
               "app/agent/baseline.py", "app/agent/registry.py", "app/agent/trace.py"}
    changed = [p for p, h in freeze["file_sha256"].items() if p.startswith("app/") and p not in allowed
               and hashlib.sha256((ROOT / p).read_bytes()).hexdigest() != h]
    assert changed == []
